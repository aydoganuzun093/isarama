import asyncio
import csv
import json
from urllib.parse import urlencode

from playwright.async_api import TimeoutError as PWTimeout, async_playwright

from ..browser import ensure_chrome_running
from ..config import CDP_URL, DETAIL_EXPORT_FIELDNAMES, FIELDNAMES
from ..storage import SessionStore, now_iso
from .base import PlatformRunner

LINKEDIN_JOBS_URL = "https://www.linkedin.com/jobs/search/"
PAGE_SIZE = 25


def clean(value: str) -> str:
    return " ".join((value or "").replace("\xa0", " ").split())


def build_search_url(keywords: str, location: str, start: int = 0) -> str:
    params = {}
    if keywords:
        params["keywords"] = keywords
    if location:
        params["location"] = location
    if start:
        params["start"] = str(start)
    params["refresh"] = "true"
    return LINKEDIN_JOBS_URL + "?" + urlencode(params)


class LinkedInPlatform(PlatformRunner):
    name = "linkedin"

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
            message="Chrome hazırlanıyor ve LinkedIn sayfası açılıyor.",
        )

        launched_now = ensure_chrome_running()

        async with async_playwright() as playwright:
            browser = await playwright.chromium.connect_over_cdp(CDP_URL)
            page = await self._pick_page(browser, prefer_new=launched_now)
            try:
                await page.goto(LINKEDIN_JOBS_URL, wait_until="commit", timeout=30000)
            except Exception:
                pass
            try:
                await page.bring_to_front()
            except Exception:
                pass

        self.store.update_session(
            session_id,
            status="awaiting_login",
            message="LinkedIn açıldı. Giriş yapın, ardından 'Aramayı Başlat' düğmesine basın.",
        )

    async def _run_async(self, session_id: str, session: dict) -> None:
        self.store.update_session(
            session_id,
            status="running",
            message="LinkedIn araması başlatılıyor.",
        )

        launched_now = ensure_chrome_running()

        prefs = session["preferences"]
        keywords = prefs.get("search_text", "")
        location = prefs.get("city", "")
        max_pages = int(prefs.get("max_pages", 500))

        output_path = self.store.csv_path(session_id, self.name)
        with output_path.open("w", newline="", encoding="utf-8") as handle:
            csv.DictWriter(handle, fieldnames=FIELDNAMES).writeheader()

        seen: set[tuple] = set()

        async with async_playwright() as playwright:
            browser = await playwright.chromium.connect_over_cdp(CDP_URL)
            page = await self._pick_page(browser, prefer_new=launched_now)

            for page_index in range(max_pages):
                start = page_index * PAGE_SIZE
                url = build_search_url(keywords, location, start)

                self.store.update_session(
                    session_id,
                    status="running",
                    message=f"Sayfa {page_index + 1} yükleniyor (start={start}).",
                    results_count=len(seen),
                )

                try:
                    await page.goto(url, wait_until="commit", timeout=30000)
                except Exception:
                    pass

                try:
                    await page.bring_to_front()
                except Exception:
                    pass

                try:
                    await page.wait_for_selector(
                        ".jobs-search-results__list, .scaffold-layout__list",
                        timeout=15000,
                    )
                except PWTimeout:
                    pass

                try:
                    await page.wait_for_load_state("networkidle", timeout=10000)
                except PWTimeout:
                    pass

                rows = await self._extract_rows(page)

                if not rows:
                    print(f"[DONE] LinkedIn {session_id} Sayfa {page_index + 1} -> Sonuç yok, durduruluyor.")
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
                    message=f"Sayfa {page_index + 1} işlendi. {new_count} yeni kayıt.",
                    results_count=len(seen),
                )

                print(
                    f"[OK] LinkedIn {session_id} Sayfa {page_index + 1} -> "
                    f"{len(rows)} satır. new={new_count} unique={len(seen)}"
                )

                if new_count == 0:
                    print(f"[DONE] LinkedIn {session_id} Yeni kayıt yok, durduruluyor.")
                    break

        self.store.update_session(
            session_id,
            status="completed",
            message=f"LinkedIn araması tamamlandı. {len(seen)} benzersiz ilan kaydedildi.",
            results_count=len(seen),
        )

    async def _prepare_detail_async(self, session_id: str, session: dict) -> None:
        self.store.update_session(
            session_id,
            detail_status="preparing_browser",
            detail_message="Chrome hazırlanıyor ve LinkedIn açılıyor.",
        )

        launched_now = ensure_chrome_running()

        async with async_playwright() as playwright:
            browser = await playwright.chromium.connect_over_cdp(CDP_URL)
            page = await self._pick_page(browser, prefer_new=launched_now)
            try:
                await page.goto(LINKEDIN_JOBS_URL, wait_until="commit", timeout=30000)
            except Exception:
                pass
            try:
                await page.bring_to_front()
            except Exception:
                pass

        self.store.update_session(
            session_id,
            detail_status="awaiting_login",
            detail_message=(
                "LinkedIn açıldı. Giriş yaptıysanız panelden detay toplamayı başlatabilirsiniz. "
                "Giriş yapmadıysanız önce giriş yapın."
            ),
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
            detail_message=f"{len(detail_rows)} LinkedIn ilanı için detay toplama başlatıldı.",
            detail_results_count=0,
        )

        launched_now = ensure_chrome_running()
        collected: list[dict] = []

        async with async_playwright() as playwright:
            browser = await playwright.chromium.connect_over_cdp(CDP_URL)
            page = await self._pick_page(browser, prefer_new=launched_now)
            try:
                await page.goto(LINKEDIN_JOBS_URL, wait_until="commit", timeout=30000)
            except PWTimeout:
                pass
            try:
                await page.bring_to_front()
            except Exception:
                pass

            try:
                await page.wait_for_load_state("networkidle", timeout=10000)
            except PWTimeout:
                pass

            if not await self._is_logged_in(page):
                raise RuntimeError(
                    "LinkedIn oturumu doğrulanamadı. Detay toplamadan önce LinkedIn'e giriş yapıp tekrar deneyin."
                )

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
            detail_message=f"LinkedIn ilan detayları tamamlandı. {len(collected)} kayıt JSON ve CSV olarak kaydedildi.",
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
                        if "linkedin.com" in (page.url or "").lower():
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

    async def _is_logged_in(self, page) -> bool:
        return await page.evaluate(
            r"""() => {
                const href = window.location.href;
                if (
                    href.includes('/login') ||
                    href.includes('/checkpoint') ||
                    href.includes('/authwall')
                ) {
                    return false;
                }

                if (document.querySelector('.authwall-join-form, [class*="authwall"]')) {
                    return false;
                }

                const indicators = [
                    'a[href*="/messaging/"]',
                    'a[href*="/notifications/"]',
                    '.global-nav__me-photo',
                    '[data-test-id="main-nav-profile"]',
                    'img[src*="profile-displayphoto"]',
                ];

                for (const sel of indicators) {
                    if (document.querySelector(sel)) return true;
                }

                return false;
            }"""
        )

    async def _wait_for_detail_ready(self, page) -> None:
        selectors = [
            "h1",
            'a[href*="/company/"]',
            ".jobs-description",
            ".jobs-description-content",
            "#job-details",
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
            pass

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
                await page.bring_to_front()
            except Exception:
                pass

            try:
                await page.wait_for_load_state("networkidle", timeout=10000)
            except PWTimeout:
                pass

            await self._wait_for_detail_ready(page)

            if not await self._is_logged_in(page):
                raise PermissionError("LinkedIn oturumu doğrulanamadı veya oturum kapanmış görünüyor.")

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

                // Job title
                const title = firstText([
                    "h1",
                    ".jobs-unified-top-card__job-title",
                    ".jobs-unified-top-card__job-title h1",
                    ".t-24.t-bold.inline",
                ]);
                addField("Pozisyon", title);

                // Company name - from /company/ links
                let company = "";
                const companyLinks = Array.from(document.querySelectorAll('a[href*="/company/"]'));
                for (const link of companyLinks) {
                    const text = toText(link);
                    if (text && text.length > 1 && text.length < 200) {
                        company = text;
                        break;
                    }
                }
                addField("Şirket", company);

                // Location metadata
                const metaTexts = Array.from(document.querySelectorAll(
                    ".jobs-unified-top-card__bullet, " +
                    ".jobs-unified-top-card__workplace-type, " +
                    ".jobs-unified-top-card__metadata-item, " +
                    ".jobs-unified-top-card__subtitle-primary-grouping span"
                ))
                    .map((el) => toText(el))
                    .filter(Boolean);
                if (metaTexts.length) {
                    addField("Konum / Meta", metaTexts.join(" · "));
                }

                // Applicant count
                addField("Başvuru Sayısı", firstText([
                    ".jobs-unified-top-card__applicant-count",
                    ".num-applicants__caption",
                    ".jobs-unified-top-card__hiring-insigh",
                ]));

                // Work type / employment type buttons
                const workTypeTexts = Array.from(document.querySelectorAll(
                    ".jobs-unified-top-card__job-insight span, " +
                    ".jobs-unified-top-card__workplace-type"
                ))
                    .map((el) => toText(el))
                    .filter(Boolean);
                if (workTypeTexts.length) {
                    addField("Çalışma Türü", workTypeTexts.join(" | "));
                }

                // Job description body
                const descNode = document.querySelector(
                    "#job-details, " +
                    ".jobs-description-content__text, " +
                    ".jobs-description__content, " +
                    ".jobs-description, " +
                    ".jobs-box__html-content"
                );
                if (descNode) {
                    addField("İş Tanımı", toText(descNode));
                }

                // Sections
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

                if (descNode) {
                    addSection("İş Tanımı", toText(descNode));
                }

                const topCard = document.querySelector(
                    ".jobs-unified-top-card, " +
                    ".jobs-details-top-card"
                );
                if (topCard) {
                    addSection("İlan Özeti", toText(topCard));
                }

                const mainEl = document.querySelector('[id="workspace"], main[id], [role="main"]');
                const bodyText = toText(mainEl || document.body);

                return {
                    title,
                    fields,
                    sections,
                    bodyText,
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

    async def _extract_rows(self, page) -> list[dict]:
        raw = await page.evaluate(r"""() => {
            const results = [];
            const seen = new Set();

            const items = Array.from(document.querySelectorAll(
                'li.jobs-search-results__list-item, ' +
                'li.scaffold-layout__list-detail-item, ' +
                'div[data-job-id]'
            ));

            for (const item of items) {
                const titleLink = item.querySelector(
                    'a.job-card-list__title--link, ' +
                    'a.job-card-container__link, ' +
                    'a[href*="/jobs/view/"]'
                );
                if (!titleLink) continue;

                const href = titleLink.href || '';
                if (!href.includes('/jobs/view/')) continue;
                if (seen.has(href)) continue;
                seen.add(href);

                const idMatch = href.match(/\/jobs\/view\/(\d+)/);
                const ilan_no = idMatch ? idMatch[1] : '';
                const title = (titleLink.textContent || '').replace(/\s+/g, ' ').trim();

                let employer = '';
                for (const sel of [
                    '.job-card-container__company-name',
                    'a.job-card-container__company-name',
                    '.artdeco-entity-lockup__subtitle span',
                    'span.job-card-container__primary-description',
                ]) {
                    const el = item.querySelector(sel);
                    if (el) { employer = (el.textContent || '').replace(/\s+/g, ' ').trim(); break; }
                }

                const metaItems = Array.from(item.querySelectorAll(
                    'li.job-card-container__metadata-item, ' +
                    '.artdeco-entity-lockup__caption li'
                ));

                const workplace = metaItems.length > 0
                    ? (metaItems[0].textContent || '').replace(/\s+/g, ' ').trim()
                    : '';

                const isyeri_turu = metaItems.length > 1
                    ? (metaItems[1].textContent || '').replace(/\s+/g, ' ').trim()
                    : '';

                let deadline = '';
                const timeEl = item.querySelector('time, .job-card-container__listed-status');
                if (timeEl) {
                    deadline = (timeEl.textContent || timeEl.getAttribute('datetime') || '').replace(/\s+/g, ' ').trim();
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
