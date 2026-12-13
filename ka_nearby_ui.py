"""Korean Air 2-passenger mileage prestige scanner (sequential 5-city batches, UI warmup + calendarFareMatrix fetch)."""
import argparse
import asyncio
from datetime import date, datetime, timedelta
import json
import os
import re
import tempfile
from pathlib import Path

from playwright.async_api import async_playwright
from playwright_stealth import Stealth

CHROME_PATH = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
KA_HOME = "https://www.koreanair.com/"
LOGIN_CHECK_API = "/api/li/auth/isUserLoggedIn"
MATRIX_API = "/api/ap/booking/avail/calendarFareMatrix"
ENV_FILE = Path(__file__).resolve().parent / ".env"
LOG_FILE = Path(__file__).resolve().parent / "ka_nearby_ui.log"


def load_dotenv(path: Path = ENV_FILE):
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


load_dotenv()

DEFAULT_ID = os.environ.get("KA_ID", "")
DEFAULT_PW = os.environ.get("KA_PW", "")
DEFAULT_CITIES = "FRA,PRG,BUD,LIS,VIE,FCO,MXP,SYD,AKL,YYZ"
CITY_NAMES = {
    "FRA": "프랑크푸르트",
    "PRG": "프라하",
    "BUD": "부다페스트",
    "LIS": "리스본",
    "VIE": "빈",
    "FCO": "로마",
    "MXP": "밀라노",
    "SYD": "시드니",
    "BNE": "브리즈번",
    "AKL": "오클랜드",
    "JFK": "뉴욕(JFK)",
    "EWR": "뉴욕(뉴어크)",
    "YYZ": "토론토",
}
DEFAULT_TRAVELERS = [
    {
        "travellerType": "ADT",
        "fqtvNumber": os.environ.get("KA_SKYPASS_1", ""),
        "lastName": os.environ.get("KA_LAST_1", ""),
        "firstName": os.environ.get("KA_FIRST_1", ""),
        "discountCode": "",
    },
    {
        "travellerType": "ADT",
        "fqtvNumber": os.environ.get("KA_SKYPASS_2", ""),
        "lastName": os.environ.get("KA_LAST_2", ""),
        "firstName": os.environ.get("KA_FIRST_2", ""),
        "discountCode": "",
    },
]
EXTRA_PAX_NAME = f"{DEFAULT_TRAVELERS[1]['lastName']} {DEFAULT_TRAVELERS[1]['firstName']}".strip()
DOW_KO = ["월", "화", "수", "목", "금", "토", "일"]


class AbortScanError(RuntimeError):
    """Raised on Akamai 403, /booking/search redirect, or empty calendar response."""


def log_line(msg: str, log_path: Path | None = None):
    ts = datetime.now().strftime("%H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    if log_path:
        with log_path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")


def default_target_date(days_ahead: int = 360) -> str:
    return (date.today() + timedelta(days=days_ahead)).strftime("%Y-%m-%d")


def parse_matrix_prestige(data: dict) -> dict:
    """Extract date range and exact KEBONUSPR (Prestige) dates from calendarFareMatrix JSON."""
    bounds = data.get("boundFareCalendarList") or []
    cal = bounds[0].get("fareCalendarList") or [] if bounds else []
    dates = []
    prestige = []
    for item in cal:
        ymd = item.get("departureDate") or ""
        if len(ymd) != 8:
            continue
        dt = datetime.strptime(ymd, "%Y%m%d").date()
        iso = dt.isoformat()
        dates.append(iso)
        if item.get("emptyFare"):
            continue
        fams = item.get("fareFamilyList") or []
        statuses = item.get("fareFamilyStatus") or []
        infos = item.get("travellerTypeFareInfoList") or []
        for idx, fam in enumerate(fams):
            if fam != "KEBONUSPR":
                continue
            st = (statuses[idx] if idx < len(statuses) else "") or ""
            if any(k in st.upper() for k in ("SOLD", "EMPTY", "WAIT", "CLOSE")):
                continue
            fare = infos[idx][0] if idx < len(infos) and infos[idx] else {}
            prestige.append({
                "date": f"{iso} ({DOW_KO[dt.weekday()]})",
                "peak": bool(item.get("peakSeason")),
                "fareFamily": fam,
                "mileage": fare.get("mileage"),
                "totalAmount": fare.get("totalAmount"),
            })
            break
    return {
        "range": f"{dates[0]} ~ {dates[-1]}" if dates else "",
        "total_days": len(dates),
        "has_prestige": bool(prestige),
        "prestige_dates": prestige,
    }


async def read_ksessionid(page) -> str:
    ksid = await page.evaluate("""() => {
        for (let i = 0; i < sessionStorage.length; i++) {
            const k = sessionStorage.key(i);
            if (k && k.toLowerCase().includes('ksession')) return sessionStorage.getItem(k);
        }
        const m = document.cookie.match(/ksessionid=([^;]+)/i);
        return m ? m[1] : '';
    }""")
    if not ksid:
        for c in await page.context.cookies():
            if "ksession" in c["name"].lower():
                return c["value"]
    return ksid or ""


async def check_signed_in(page) -> bool:
    return bool(await page.evaluate(f"""async () => {{
        try {{
            const r = await fetch('{LOGIN_CHECK_API}', {{ credentials: 'include', headers: {{ Accept: 'application/json' }} }});
            const j = await r.json();
            return Boolean(j.signinStatus);
        }} catch {{ return false; }}
    }}"""))


async def setup_viewport(ctx, page, hidden: bool):
    cdp = await ctx.new_cdp_session(page)
    win = await cdp.send("Browser.getWindowForTarget")
    if hidden:
        await cdp.send("Browser.setWindowBounds", {
            "windowId": win["windowId"],
            "bounds": {"left": -32000, "top": -32000, "width": 1920, "height": 1072, "windowState": "normal"},
        })
    else:
        await cdp.send("Browser.setWindowBounds", {
            "windowId": win["windowId"],
            "bounds": {"windowState": "maximized"},
        })
    await page.set_viewport_size({"width": 1920, "height": 1072})


async def ensure_logged_in(page) -> str:
    if not DEFAULT_ID or not DEFAULT_PW:
        raise AbortScanError("KA_ID/KA_PW missing in .env")

    await page.goto(KA_HOME, wait_until="domcontentloaded", timeout=45000)
    await page.wait_for_timeout(2000)

    cookie_btn = page.get_by_role("button", name="모든 쿠키 허용")
    try:
        await cookie_btn.wait_for(state="visible", timeout=5000)
        await cookie_btn.click()
        await page.wait_for_timeout(400)
    except Exception:
        pass

    signed_in = await check_signed_in(page)
    mileage_btn = page.get_by_role("button", name="마일리지 예매")
    await mileage_btn.wait_for(state="visible", timeout=20000)
    await mileage_btn.click()
    await page.wait_for_timeout(700)

    if not signed_in:
        dlg = page.locator(".dialog.-login.-active")
        await dlg.wait_for(state="visible", timeout=10000)
        await dlg.get_by_role("textbox", name=re.compile(r"아이디")).fill(DEFAULT_ID)
        await dlg.get_by_role("textbox", name=re.compile(r"비밀번호")).fill(DEFAULT_PW)
        await dlg.get_by_role("button", name="로그인", exact=True).click()

        # Poll signinStatus instead of fixed sleep
        for _ in range(30):
            await page.wait_for_timeout(500)
            if await check_signed_in(page):
                signed_in = True
                break
        if not signed_in:
            raise AbortScanError("Login verification failed (signinStatus remained false)")

        await mileage_btn.wait_for(state="visible", timeout=20000)
        await mileage_btn.click()
        await page.wait_for_timeout(600)

    await page.locator("label").filter(has_text="편도").click()
    await page.wait_for_timeout(400)
    return await read_ksessionid(page)


async def warmup_via_ui_search(page, city: str, target: date) -> tuple[str, dict]:
    """Perform 1 real 2-pax UI search to /booking/calendar-fare-bonus and capture its matrix JSON."""
    city_label = CITY_NAMES.get(city, city)

    # 1. Select 2nd family passenger (2 pax)
    if EXTRA_PAX_NAME:
        await page.get_by_role("button", name=re.compile(r"탑승객")).first.click()
        await page.wait_for_timeout(500)
        pat = re.compile(r"\s+".join(re.escape(part) for part in EXTRA_PAX_NAME.split()), re.I)
        pax_item = page.locator("#popupArea li.ui-passenger__list-item").filter(has_text=pat).first
        await pax_item.wait_for(state="visible", timeout=10000)
        if not await pax_item.locator("input[type='checkbox']").first.is_checked():
            await pax_item.locator("kds-checkbox").first.click()
            await page.wait_for_timeout(300)
        await page.locator("#popupArea kds-button:visible").filter(has_text="선택").first.click()
        await page.wait_for_timeout(400)

    # 2. Destination
    await page.locator("button.ui-fromto__button.-order3").first.click()
    await page.wait_for_timeout(500)
    combo = page.get_by_role("combobox", name="도착지 검색")
    await combo.wait_for(state="visible", timeout=10000)
    await combo.fill("")
    await combo.press_sequentially(city, delay=60)
    opt = page.get_by_role("option", name=re.compile(rf"\b{re.escape(city)}\b")).first
    await opt.wait_for(state="visible", timeout=8000)
    await opt.click()
    await page.wait_for_timeout(500)

    # 3. Departure date (2-month desktop calendar)
    await page.get_by_role("button", name=re.compile(r"출발일")).click()
    await page.wait_for_timeout(700)
    month_loc = page.locator(".ui-datepicker__calendar-month-text")
    month_pat = re.compile(rf"{target.year}년\s*{target.month}월")
    next_btn = page.locator("#popupArea button:visible").filter(has_text="다음 2달").first
    for _ in range(12):
        cand = month_loc.filter(has_text=month_pat).first
        if await cand.count() > 0 and await cand.is_visible():
            break
        await next_btn.wait_for(state="visible", timeout=5000)
        await next_btn.click()
        await page.wait_for_timeout(200)

    cal = page.locator(".ui-datepicker__calendar").filter(
        has=page.locator(".ui-datepicker__calendar-month-text", has_text=month_pat)
    ).first
    await cal.locator("td[role='button']").filter(has_text=re.compile(rf"(?:^|\s){target.day}일,")).first.click()
    await page.wait_for_timeout(400)

    # 4. Ensure nearby dates checked
    cb = page.get_by_role("checkbox", name="가까운 날짜 함께 조회").first
    if not await cb.is_checked():
        await page.get_by_text("가까운 날짜 함께 조회", exact=True).first.click()
        await page.wait_for_timeout(300)

    # 5. Capture calendarFareMatrix response during search click & detect /booking/search redirect immediately
    captured: dict = {}

    async def on_resp(resp):
        if MATRIX_API in resp.url:
            captured["status"] = resp.status
            try:
                captured["body"] = await resp.json()
            except Exception:
                captured["body"] = {"raw": (await resp.text())[:300]}

    page.on("response", on_resp)
    try:
        await page.get_by_role("button", name="항공편 검색").first.click()
        td_loc = page.locator("table td:visible").filter(
            has_text=re.compile(r"일반석|프리미엄석|프레스티지|일등석|좌석 없음|운항편 없음")
        ).first

        for _ in range(50):  # up to 20s, polling every 400ms
            await page.wait_for_timeout(400)
            if "/booking/search" in page.url:
                raise AbortScanError(f"warmup redirected to /booking/search ({city_label}, Akamai/empty block)")
            if captured.get("status") and captured["status"] != 200:
                raise AbortScanError(f"warmup HTTP {captured['status']} ({city_label})")
            if "/booking/calendar-fare-bonus" in page.url and await td_loc.is_visible():
                break
        else:
            raise AbortScanError(f"warmup timed out waiting for calendar table ({city_label}, url={page.url})")
    finally:
        page.remove_listener("response", on_resp)

    ksid = await read_ksessionid(page)
    return ksid, captured


async def fetch_calendar_matrix(page, ksid: str, origin: str, dest: str, anchor: date, travelers: list[dict]) -> dict:
    payload = {
        "commercialFareFamilies": ["KEBONUSNEW"],
        "sta": False,
        "adult": len(travelers),
        "child": 0,
        "infant": 0,
        "segmentList": [{
            "departureDate": anchor.strftime("%Y%m%d"),
            "departureAirport": origin,
            "arrivalAirport": dest,
        }],
        "travelers": travelers,
        "corporateCode": "",
        "type": "[KeCalendarFareBonusMatrixRequest] Set KeCalendarFareBonusMatrixRequest",
    }
    res = await page.evaluate(
        """async ({ url, ksid, payload }) => {
            const headers = {
                'Content-Type': 'application/json',
                'Accept': 'application/json',
                'channel': 'pc',
                'timestamp': String(Date.now()),
                'x-queueit-ajaxpageurl': 'https%3A%2F%2Fwww.koreanair.com%2Fbooking%2Fcalendar-fare-bonus',
            };
            if (ksid) {
                headers['ksessionid'] = ksid;
                headers['x-session-id'] = ksid;
            }
            const r = await fetch(url, {
                method: 'POST',
                credentials: 'include',
                headers,
                body: JSON.stringify(payload),
            });
            return { status: r.status, text: await r.text() };
        }""",
        {"url": MATRIX_API, "ksid": ksid, "payload": payload},
    )
    try:
        body = json.loads(res["text"])
    except Exception:
        body = {"raw": res["text"][:300]}
    return {"status": res["status"], "body": body}


async def run(args):
    cities = [c.strip().upper() for c in args.cities.split(",") if c.strip()]
    start_date = datetime.strptime(args.date, "%Y-%m-%d").date()
    today = date.today()
    hidden = args.hidden
    travelers = DEFAULT_TRAVELERS

    log_path = Path(args.log) if args.log else None
    if log_path:
        log_path.write_text("", encoding="utf-8")

    launch_opts = {
        "headless": False,
        "viewport": {"width": 1920, "height": 1072},
        "locale": "ko-KR",
        "args": [
            "--window-size=1920,1072",
            "--disable-blink-features=AutomationControlled",
            "--no-sandbox",
        ] + (["--window-position=-32000,-32000"] if hidden else ["--start-maximized"]),
    }
    if Path(CHROME_PATH).exists():
        launch_opts["executable_path"] = CHROME_PATH

    out_data = {
        "start_date": args.date,
        "step_days": args.step_days,
        "max_steps": args.max_steps,
        "passenger_count": len(travelers),
        "aborted": False,
        "abort_reason": None,
        "cities": {},
    }

    batch_size = args.batch_size if args.batch_size > 0 else len(cities)
    batches = [cities[i : i + batch_size] for i in range(0, len(cities), batch_size)]

    def save_results():
        if args.out:
            Path(args.out).write_text(json.dumps(out_data, ensure_ascii=False, indent=2), encoding="utf-8")

    for b_idx, batch in enumerate(batches, start=1):
        if out_data["aborted"]:
            break
        batch_labels = [CITY_NAMES.get(c, c) for c in batch]
        log_line(f"[BATCH {b_idx}/{len(batches)}] 새 임시 프로필 기동: {batch_labels}", log_path)

        with tempfile.TemporaryDirectory(prefix=f"ka_scan_b{b_idx}_", ignore_cleanup_errors=True) as tmp_profile:
            opts = dict(launch_opts, user_data_dir=tmp_profile)
            try:
                async with Stealth().use_async(async_playwright()) as p:
                    ctx = await p.chromium.launch_persistent_context(**opts)
                    try:
                        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                        await setup_viewport(ctx, page, hidden)
                        ksid = await ensure_logged_in(page)
                        ksid_w, warmup_resp = await warmup_via_ui_search(page, batch[0], start_date)
                        ksid = ksid_w or ksid
                        log_line(
                            f"[INFO] batch={b_idx} warmup_ok url={page.url} start={args.date} "
                            f"step=-{args.step_days}d max={args.max_steps} pax={len(travelers)} ksid={'yes' if ksid else 'no'}",
                            log_path,
                        )

                        for c_idx, city in enumerate(batch):
                            city_label = CITY_NAMES.get(city, city)
                            cur = start_date
                            steps_log = []
                            city_res = {
                                "city_name": city_label,
                                "has_prestige": False,
                                "found_at_step": None,
                                "found_range": None,
                                "prestige_dates": [],
                                "searched_steps": 0,
                                "steps": steps_log,
                            }

                            for step in range(1, args.max_steps + 1):
                                if "/booking/search" in page.url:
                                    raise AbortScanError(f"redirected to /booking/search at {city_label} step={step}")

                                # Reuse warmup response for batch[0] step 1 (avoid duplicate call)
                                if c_idx == 0 and step == 1 and warmup_resp.get("status") == 200:
                                    resp = warmup_resp
                                else:
                                    resp = await fetch_calendar_matrix(page, ksid, args.origin, city, cur, travelers)

                                if resp["status"] != 200:
                                    raise AbortScanError(f"[{city_label}] step={step}/{args.max_steps} HTTP {resp['status']}")

                                parsed = parse_matrix_prestige(resp["body"])
                                if parsed["total_days"] == 0:
                                    raise AbortScanError(f"[{city_label}] step={step}/{args.max_steps} empty calendar (0d)")

                                date_labels = [x["date"] for x in parsed["prestige_dates"]]
                                steps_log.append({
                                    "step": step,
                                    "anchor": cur.isoformat(),
                                    "range": parsed["range"],
                                    "total_days": parsed["total_days"],
                                    "prestige": date_labels,
                                })
                                flag = f"YES {date_labels}" if parsed["has_prestige"] else "NO"
                                log_line(
                                    f"[B{b_idx}:{city_label}] step={step}/{args.max_steps} anchor={cur.isoformat()} "
                                    f"range={parsed['range']} ({parsed['total_days']}d) prestige={flag}",
                                    log_path,
                                )

                                if parsed["has_prestige"]:
                                    city_res.update({
                                        "has_prestige": True,
                                        "found_at_step": step,
                                        "found_range": parsed["range"],
                                        "prestige_dates": parsed["prestige_dates"],
                                        "searched_steps": step,
                                    })
                                    break

                                city_res["searched_steps"] = step
                                next_cur = cur - timedelta(days=args.step_days)
                                if next_cur < today:
                                    next_cur = today
                                if next_cur == cur:
                                    break
                                cur = next_cur
                                await page.wait_for_timeout(350)

                            out_data["cities"][city] = city_res
                            save_results()
                    finally:
                        await ctx.close()
            except AbortScanError as ae:
                out_data["aborted"] = True
                out_data["abort_reason"] = str(ae)
                log_line(f"[ABORT] {ae}", log_path)
                save_results()
                break
            except Exception as e:
                out_data["aborted"] = True
                out_data["abort_reason"] = f"batch {b_idx} error: {e}"
                log_line(f"[ABORT] batch={b_idx} error={e}", log_path)
                save_results()
                break

    save_results()
    if args.out:
        log_line(f"[SAVED] {args.out}", log_path)


def self_check():
    sample = {
        "boundFareCalendarList": [{
            "fareCalendarList": [
                {"departureDate": "20270226", "emptyFare": False, "peakSeason": False,
                 "fareFamilyList": ["KEBONUSEY", "KEBONUSPR"],
                 "fareFamilyStatus": ["", ""],
                 "travellerTypeFareInfoList": [[{"mileage": "70000"}], [{"mileage": "125000", "totalAmount": "720800"}]]},
                {"departureDate": "20270227", "emptyFare": False, "peakSeason": False,
                 "fareFamilyList": ["KEBONUSPRM", "KEBONUSPR"],
                 "fareFamilyStatus": ["", "SOLD_OUT"],
                 "travellerTypeFareInfoList": [[{"mileage": "90000"}], [{"mileage": "125000"}]]},
            ]
        }]
    }
    res = parse_matrix_prestige(sample)
    assert res["total_days"] == 2 and res["range"] == "2027-02-26 ~ 2027-02-27", res
    assert res["has_prestige"] and len(res["prestige_dates"]) == 1, res
    assert res["prestige_dates"][0]["date"] == "2027-02-26 (금)" and res["prestige_dates"][0]["mileage"] == "125000", res
    print("self_check OK")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--origin", default="sel")
    ap.add_argument("--cities", default=DEFAULT_CITIES, help="Comma-separated airport codes")
    ap.add_argument("--date", default=default_target_date(360), help="Start anchor date YYYY-MM-DD (default: today+360d)")
    ap.add_argument("--step-days", type=int, default=30, help="Days to step backward per iteration")
    ap.add_argument("--max-steps", type=int, default=9, help="Max iterations per city")
    ap.add_argument("--batch-size", type=int, default=5, help="New Chrome profile per N cities")
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent / "ka_nearby_results.json"))
    ap.add_argument("--log", default=str(LOG_FILE))
    ap.add_argument("--hidden", action="store_true", help="Hide browser window off-screen")
    ap.add_argument("--self-check", action="store_true")
    cli_args = ap.parse_args()
    if cli_args.self_check:
        self_check()
    else:
        asyncio.run(run(cli_args))
