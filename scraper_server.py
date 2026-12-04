import os
import re
import base64
import asyncio
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel
import httpx
from playwright.async_api import async_playwright

app = FastAPI()

API_SECRET = os.getenv("TACHOMETR_SCRAPER_SECRET", "")
TWOCAPTCHA_KEY = os.getenv("TWOCAPTCHA_API_KEY", "")


class ScrapeRequest(BaseModel):
    vin: str
    cislo_protokolu: str


@app.get("/")
@app.get("/health")
async def health():
    return {"status": "ok", "service": "AutoRentgen Tachometr API"}


async def solve_image_captcha(image_bytes: bytes) -> str:
    if not TWOCAPTCHA_KEY:
        raise RuntimeError("Chybi TWOCAPTCHA_API_KEY")

    b64 = base64.b64encode(image_bytes).decode("utf-8")

    async with httpx.AsyncClient(timeout=60) as client:
        res = await client.post(
            "https://2captcha.com/in.php",
            data={"key": TWOCAPTCHA_KEY, "method": "base64", "body": b64, "json": 1},
        )
        data = res.json()
        if data.get("status") != 1:
            raise RuntimeError(f"2Captcha chyba odeslani: {data}")
        captcha_id = data["request"]

        for _ in range(20):
            await asyncio.sleep(2.5)
            poll = await client.get(
                "https://2captcha.com/res.php",
                params={"key": TWOCAPTCHA_KEY, "action": "get", "id": captcha_id, "json": 1},
            )
            p_data = poll.json()
            if p_data.get("status") == 1:
                return p_data["request"].strip()
            if p_data.get("request") != "CAPCHA_NOT_READY":
                raise RuntimeError(f"2Captcha chyba vysledku: {p_data}")

    raise TimeoutError("Vyprsel limit pro vyreseni CAPTCHA")


def parse_cz_date(raw: str) -> str | None:
    m = re.search(r"(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})", raw)
    if not m:
        return None
    d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    return f"{y:04d}-{mo:02d}-{d:02d}"


def parse_km(raw: str) -> int | None:
    digits = re.sub(r"[^\d]", "", raw)
    return int(digits) if digits else None


@app.post("/scrape-km")
async def scrape_km(req: ScrapeRequest, authorization: str = Header(default="")):
    if API_SECRET and authorization != f"Bearer {API_SECRET}":
        raise HTTPException(status_code=401, detail="Neplatny token")

    vin = req.vin.strip().upper()
    protokol = req.cislo_protokolu.strip().upper()

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(locale="cs-CZ")
        page = await context.new_page()

        try:
            await page.goto("https://www.kontrolatachometru.cz/", wait_until="networkidle", timeout=30000)

            inputs = page.locator("input[type='text']")
            await inputs.nth(0).fill(vin)
            await inputs.nth(1).fill(protokol)

            captcha_img = page.locator("img[src*='captcha'], img[id*='Captcha'], .captcha img").first
            img_bytes = await captcha_img.screenshot()
            captcha_text = await solve_image_captcha(img_bytes)

            await inputs.nth(2).fill(captcha_text)
            await page.locator("button[type='submit'], input[type='submit']").first.click()
            await page.wait_for_load_state("networkidle", timeout=20000)

            records = []
            rows = await page.locator("table tr").all()
            for row in rows:
                cells = [c.strip() for c in await row.all_inner_texts()]
                if len(cells) < 2:
                    continue
                row_text = " | ".join(cells)
                datum = parse_cz_date(row_text)
                if not datum:
                    continue

                km_val = None
                typ = None
                for cell in cells:
                    if "km" in cell.lower() or re.fullmatch(r"[\d\s]{1,9}", cell):
                        candidate = parse_km(cell)
                        if candidate is not None and candidate >= 0:
                            km_val = candidate
                    elif any(k in cell.lower() for k in ["pravidel", "eviden", "opakovan", "emis"]):
                        typ = cell

                if km_val is not None:
                    records.append({
                        "datum": datum,
                        "km": km_val,
                        "typ_prohlidky": typ or "STK / Emise",
                    })

            return {"vin": vin, "records": records}
        finally:
            await browser.close()
