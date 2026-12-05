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


async def inspect_page(page) -> dict:
    inputs_info = []
    all_inputs = page.locator("input")
    for i in range(await all_inputs.count()):
        el = all_inputs.nth(i)
        inputs_info.append({
            "type": await el.get_attribute("type"),
            "name": await el.get_attribute("name"),
            "id": await el.get_attribute("id"),
            "placeholder": await el.get_attribute("placeholder"),
            "visible": await el.is_visible(),
        })

    buttons_info = []
    all_btns = page.locator("button, input[type='submit'], input[type='button']")
    for i in range(await all_btns.count()):
        el = all_btns.nth(i)
        tag = await el.evaluate("e => e.tagName")
        label = (await el.inner_text()) if tag == "BUTTON" else (await el.get_attribute("value"))
        buttons_info.append({
            "tag": tag,
            "type": await el.get_attribute("type"),
            "id": await el.get_attribute("id"),
            "text": (label or "").strip(),
            "visible": await el.is_visible(),
        })

    images_info = []
    all_imgs = page.locator("img")
    for i in range(await all_imgs.count()):
        el = all_imgs.nth(i)
        src = (await el.get_attribute("src")) or ""
        images_info.append({
            "id": await el.get_attribute("id"),
            "alt": await el.get_attribute("alt"),
            "src": src[:120],
            "visible": await el.is_visible(),
        })

    iframes_info = []
    all_iframes = page.locator("iframe")
    for i in range(await all_iframes.count()):
        fr = all_iframes.nth(i)
        iframes_info.append({
            "src": await fr.get_attribute("src"),
            "title": await fr.get_attribute("title"),
            "visible": await fr.is_visible(),
        })

    forms_html = []
    all_forms = page.locator("form")
    for i in range(await all_forms.count()):
        f = all_forms.nth(i)
        forms_html.append((await f.inner_html())[:2500])

    body_text = (await page.locator("body").inner_text())[:1000]

    return {
        "url": page.url,
        "title": await page.title(),
        "body_text": body_text,
        "inputs": inputs_info,
        "buttons": buttons_info,
        "images": images_info,
        "iframes": iframes_info,
        "forms_html": forms_html,
    }


async def open_browser_page(p):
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
    return browser, page


@app.get("/inspect")
async def inspect_endpoint():
    async with async_playwright() as p:
        browser, page = await open_browser_page(p)
        try:
            await page.goto(
                "https://www.kontrolatachometru.cz/",
                wait_until="domcontentloaded",
                timeout=25000,
            )
            await asyncio.sleep(2.0)
            return await inspect_page(page)
        except Exception as e:
            return JSONResponse(status_code=502, content={"detail": str(e)})
        finally:
            await browser.close()


async def run_scrape(vin: str, protokol: str) -> dict:
    vin = vin.strip().upper()
    protokol = protokol.strip().upper()

    async with async_playwright() as p:
        browser, page = await open_browser_page(p)
        try:
            await page.goto(
                "https://www.kontrolatachometru.cz/",
                wait_until="domcontentloaded",
                timeout=25000,
            )
            await asyncio.sleep(1.5)

            value_selector = (
                "input:visible:not([type='hidden']):not([type='submit'])"
                ":not([type='button']):not([type='reset']):not([type='image'])"
                ":not([type='checkbox']):not([type='radio'])"
            )
            value_inputs = page.locator(value_selector)
            count = await value_inputs.count()

            if count < 2:
                return {
                    "vin": vin,
                    "cislo_protokolu": protokol,
                    "records": [],
                    "detail": f"Nalezeno jen {count} vstupnich poli",
                    "debug": await inspect_page(page),
                }

            vin_el = None
            protokol_el = None
            captcha_el = None
            unassigned = []

            for i in range(count):
                el = value_inputs.nth(i)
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

            if vin_el is None or protokol_el is None:
                return {
                    "vin": vin,
                    "cislo_protokolu": protokol,
                    "records": [],
                    "detail": "Nepodarilo se namapovat pole VIN a Protokol",
                    "debug": await inspect_page(page),
                }

            await vin_el.fill(vin)
            await protokol_el.fill(protokol)
            await asyncio.sleep(0.5)

            if captcha_el is None and await value_inputs.count() >= 3:
                captcha_el = value_inputs.nth(2)

            form = vin_el.locator("xpath=ancestor::form[1]")

            if captcha_el is not None:
                captcha_img = form.locator(
                    "img[src*='captcha' i]:visible, img[src^='data:image']:visible, img:visible"
                ).first
                if await captcha_img.count() == 0:
                    captcha_img = page.locator(
                        "img[src*='captcha' i]:visible, img[src^='data:image']:visible"
                    ).first
                if await captcha_img.count() == 0:
                    return {
                        "vin": vin,
                        "cislo_protokolu": protokol,
                        "records": [],
                        "detail": "Chybi obrazek CAPTCHA",
                        "debug": await inspect_page(page),
                    }
                img_bytes = await captcha_img.screenshot()
                captcha_text = await solve_image_captcha(img_bytes)
                await captcha_el.fill(captcha_text)

            submit_btn = form.locator(
                "button[type='submit']:visible, input[type='submit']:visible, button:visible"
            ).first
            if await submit_btn.count() > 0:
                await submit_btn.click()
            else:
                await protokol_el.press("Enter")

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
            debug_out = None
            if not records:
                body_text = await page.locator("body").inner_text()
                for line in body_text.splitlines():
                    low = line.lower()
                    if any(w in low for w in ["chyba", "nesprávn", "neplatn", "nenalezen", "opsaný", "kód", "robot"]):
                        page_error = line.strip()
                        break
                debug_out = await inspect_page(page)

            return {
                "vin": vin,
                "cislo_protokolu": protokol,
                "records": records,
                "warning": page_error or None,
                "debug": debug_out,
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
