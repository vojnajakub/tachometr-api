import os
import re
import base64
import asyncio
from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import JSONResponse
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
    return {
        "status": "ok",
        "service": "AutoRentgen Tachometr API",
        "has_2captcha_key": bool(TWOCAPTCHA_KEY),
    }


async def solve_image_captcha(image_bytes: bytes) -> str:
    if not TWOCAPTCHA_KEY:
        raise RuntimeError("Chybi promenna TWOCAPTCHA_API_KEY v Railway")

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

        for _ in range(24):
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
    if y < 1990 or y > 2035:
        return None
    return f"{y:04d}-{mo:02d}-{d:02d}"


def parse_km(raw: str) -> int | None:
    digits = re.sub(r"[^\d]", "", raw)
    return int(digits) if digits else None


async def run_scrape(vin: str, protokol: str) -> dict:
    vin = vin.strip().upper()
    protokol = protokol.strip().upper()

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
        )
        context = await browser.new_context(
            locale="cs-CZ",
            viewport={"width": 1280, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        )
        page = await context.new_page()

        try:
            await page.goto(
                "https://www.kontrolatachometru.cz/",
                wait_until="domcontentloaded",
                timeout=25000,
            )

            text_inputs = page.locator(
                "form input[type='text']:visible, form input:not([type]):visible"
            )
            await text_inputs.first.wait_for(state="visible", timeout=15000)

            count = await text_inputs.count()
            if count < 3:
                raise RuntimeError(f"Nalezeno jen {count} viditelnych textovych poli")

            vin_el = None
            protokol_el = None
            captcha_el = None
            unassigned = []

            for i in range(count):
                el = text_inputs.nth(i)
                meta = " ".join([
                    (await el.get_attribute("name")) or "",
                    (await el.get_attribute("id")) or "",
                    (await el.get_attribute("placeholder")) or "",
                ]).lower()

                if "vin" in meta and vin_el is None:
                    vin_el = el
                elif any(k in meta for k in ["protokol", "protocol", "cislo"]) and protokol_el is None:
                    protokol_el = el
                elif any(k in meta for k in ["captcha", "kod", "code", "overov"]) and captcha_el is None:
                    captcha_el = el
                else:
                    unassigned.append(el)

            for el in unassigned:
                if vin_el is None:
                    vin_el = el
                elif protokol_el is None:
                    protokol_el = el
                elif captcha_el is None:
                    captcha_el = el

            form = vin_el.locator("xpath=ancestor::form[1]")
            captcha_img = form.locator(
                "img[src*='captcha' i]:visible, img[src^='data:image']:visible, img:visible"
            ).first

            if await captcha_img.count() == 0:
                captcha_img = page.locator("img[src*='captcha' i]:visible, img[src^='data:image']:visible").first

            if await captcha_img.count() == 0:
                raise RuntimeError("Na strance nebyl nalezen obrazek CAPTCHA")

            img_bytes = await captcha_img.screenshot()
            captcha_text = await solve_image_captcha(img_bytes)

            await vin_el.fill(vin)
            await protokol_el.fill(protokol)
            await captcha_el.fill(captcha_text)

            submit_btn = form.locator(
                "button[type='submit']:visible, input[type='submit']:visible, button:visible"
            ).first
            if await submit_btn.count() > 0:
                await submit_btn.click()
            else:
                await captcha_el.press("Enter")

            # Pockame na vysledkovou tabulku nebo chybovou hlasku (max 10 s)
            for _ in range(20):
                await asyncio.sleep(0.5)
                if await page.locator("table td").count() > 0:
                    break
                body_now = await page.locator("body").inner_text()
                if any(w in body_now.lower() for w in ["nesprávn", "neplatn", "nenalezen", "opsaný"]):
                    break

            records = []
            rows = await page.locator("table tr").all()
            for row in rows:
                cells = [c.strip() for c in await row.locator("td").all_inner_texts()]
                if len(cells) < 2:
                    continue

                datum = None
                km_val = None
                typ = None

                for cell in cells:
                    clean = cell.replace("\xa0", " ").strip()
                    if not clean:
                        continue
                    if datum is None and parse_cz_date(clean):
                        datum = parse_cz_date(clean)
                    elif km_val is None and re.fullmatch(r"[\d\s]{1,9}(\s*km)?", clean, flags=re.I):
                        candidate = parse_km(clean)
                        if candidate is not None and candidate >= 0:
                            km_val = candidate
                    elif typ is None and any(
                        k in clean.lower() for k in ["pravidel", "eviden", "opakovan", "emis", "technick"]
                    ):
                        typ = clean

                if datum and km_val is not None:
                    records.append({
                        "datum": datum,
                        "km": km_val,
                        "typ_prohlidky": typ or "STK / Emise",
                    })

            page_error = ""
            if not records:
                body_text = await page.locator("body").inner_text()
                for line in body_text.splitlines():
                    low = line.lower()
                    if any(w in low for w in ["chyba", "nesprávn", "neplatn", "nenalezen", "opsaný", "kód"]):
                        page_error = line.strip()
                        break

            return {
                "vin": vin,
                "cislo_protokolu": protokol,
                "records": records,
                "warning": page_error or None,
            }
        finally:
            await browser.close()


@app.post("/scrape-km")
async def scrape_km(req: ScrapeRequest, authorization: str = Header(default="")):
    if API_SECRET and authorization != f"Bearer {API_SECRET}":
        raise HTTPException(status_code=401, detail="Neplatny token")

    try:
        return await run_scrape(req.vin, req.cislo_protokolu)
    except Exception as e:
        return JSONResponse(status_code=502, content={"detail": str(e), "records": []})


@app.get("/test")
async def test_endpoint(
    vin: str = Query(default="TMBAA25J073006355"),
    protokol: str = Query(default="CZ-3851-24-02-2009"),
):
    try:
        return await run_scrape(vin, protokol)
    except Exception as e:
        return JSONResponse(status_code=502, content={"detail": str(e), "records": []})
