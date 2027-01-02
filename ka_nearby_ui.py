"""Korean Air 2-passenger mileage prestige scanner (10-tab sequential UI round-robin)."""
import argparse
import asyncio
import ctypes
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
import os
import re
import tempfile
import time
import traceback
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
EXTRA_PAX_NAME = f"{os.environ.get('KA_LAST_2', '')} {os.environ.get('KA_FIRST_2', '')}".strip()
KAKAO_ROOM = os.environ.get("KA_KAKAO_ROOM", "").strip()
DOW_KO = ["월", "화", "수", "목", "금", "토", "일"]
MONTH_RE = re.compile(r"(\d{4})년\s*(\d{1,2})월")
KST = timezone(timedelta(hours=9))


class AbortScanError(RuntimeError):
    """Raised on Akamai 403, /booking/search redirect, or empty calendar response."""


def log_line(msg: str, log_path: Path | None = None):
    ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    if log_path:
        with log_path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")


def send_kakao(room: str, text: str, log_path: Path | None = None) -> bool:
    """Send a multi-line message to an open KakaoTalk PC chat window via Win32 SendMessage/PostMessage."""
    if not room or not text:
        log_line(f"[KAKAO] 생략 (room='{room}', text_len={len(text or '')})", log_path)
        return False
    preview = text.splitlines()[0][:60]
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.FindWindowW(None, room)
        if not hwnd:
            log_line(f"[KAKAO] 창 없음: '{room}' (전송 생략, msg='{preview}')", log_path)
            return False
        edit = user32.FindWindowExW(hwnd, 0, "RichEdit50W", None) or user32.FindWindowExW(hwnd, 0, "RICHEDIT50W", None)
        if not edit:
            log_line(f"[KAKAO] 입력창 없음: '{room}' hwnd={hwnd} (전송 생략)", log_path)
            return False
        msg = text.replace("\r\n", "\n").replace("\n", "\r\n")
        # EM_SETSEL + EM_REPLACESEL triggers EN_CHANGE so KakaoTalk enables the Send button (WM_SETTEXT does not)
        user32.SendMessageW(edit, 0x00B1, 0, -1)   # EM_SETSEL (all)
        user32.SendMessageW(edit, 0x00C2, 1, msg)  # EM_REPLACESEL
        time.sleep(0.1)
        user32.PostMessageW(edit, 0x0100, 0x0D, 0)  # WM_KEYDOWN VK_RETURN
        time.sleep(0.05)
        user32.PostMessageW(edit, 0x0101, 0x0D, 0)  # WM_KEYUP VK_RETURN
        time.sleep(0.3)
        rem_len = user32.GetWindowTextLengthW(edit)
        if rem_len != 0:
            log_line(f"[KAKAO] '{room}' 입력창 미비움 (remaining_len={rem_len}, hwnd={hwnd}, edit={edit})", log_path)
            return False
        log_line(f"[KAKAO] '{room}' 전송 완료 (hwnd={hwnd}, msg='{preview}')", log_path)
        return True
    except Exception as e:
        log_line(f"[KAKAO] 전송 실패: {e}", log_path)
        return False


def format_step1_report(tabs: list[dict], start_date: date, first_click_time: str) -> str:
    step1_range = ""
    hits = []
    for item in tabs:
        res = item["res"]
        if not step1_range and res["steps"]:
            step1_range = res["steps"][0].get("range", "")
        if res["has_prestige"] and res["found_at_step"] == 1:
            dates = ", ".join(x["date"] for x in res["prestige_dates"])
            hits.append(f"- {item['label']}: {dates}")
    header = f"[{first_click_time}] {step1_range or start_date.isoformat()} ({len(tabs)}개 도시, 2인)"
    if hits:
        return "\n".join([header, "프레스티지 예약 가능:"] + hits)
    return f"{header}\n전 도시 프레스티지석 없음"


def format_later_hits_report(tabs: list[dict]) -> str:
    hits = []
    for item in tabs:
        res = item["res"]
        if res["has_prestige"] and (res["found_at_step"] or 0) >= 2:
            dates = ", ".join(x["date"] for x in res["prestige_dates"])
            hits.append(f"- {item['label']} ({res['found_at_step']}회차): {dates}")
    if not hits:
        return ""
    return "\n".join(["[대한항공 추가 조회 프레스티지 발견]"] + hits)


def default_target_date(days_ahead: int = 359) -> str:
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


async def check_signed_in(page) -> bool:
    return bool(await page.evaluate(f"""async () => {{
        try {{
            const r = await fetch('{LOGIN_CHECK_API}', {{ credentials: 'include', headers: {{ Accept: 'application/json' }} }});
            const j = await r.json();
            return Boolean(j.signinStatus);
        }} catch {{ return false; }}
    }}"""))


def parse_hms(hms: str) -> tuple[int, int, int]:
    parts = [int(x) for x in hms.strip().split(":")]
    if len(parts) == 2:
        return parts[0], parts[1], 0
    if len(parts) == 3:
        return parts[0], parts[1], parts[2]
    raise ValueError(f"Invalid HH:MM[:SS]: {hms}")


async def get_ka_server_utc(page) -> tuple[float, float, float]:
    """Fetch Korean Air HTTP Date header via same-origin request and return (server_sec, t0, t1)."""
    t0 = time.time()
    date_hdr = await page.evaluate(f"""async () => {{
        const r = await fetch('{LOGIN_CHECK_API}?_t=' + Date.now(), {{
            credentials: 'include', cache: 'no-store', headers: {{ Accept: 'application/json' }}
        }});
        return r.headers.get('date') || '';
    }}""")
    t1 = time.time()
    if not date_hdr:
        raise AbortScanError("Korean Air response missing Date header")
    return parsedate_to_datetime(date_hdr).timestamp(), t0, t1


def refine_offset_bounds(samples: list[tuple[float, float, float]]) -> tuple[float, float]:
    """Intersect [server_sec - t1, server_sec + 1 - t0] bounds across probes; return (offset, half_width_s)."""
    lo = max(s - t1 for s, _, t1 in samples)
    hi = min((s + 1.0) - t0 for s, t0, _ in samples)
    return (lo + hi) / 2.0, max(0.0, (hi - lo) / 2.0)


async def sync_server_offset(page, rounds: int = 3) -> tuple[float, float]:
    """Measure (server_utc - local_utc) and +-uncertainty(s) using rollover-targeted 20ms probes."""
    samples: list[tuple[float, float, float]] = []

    # Round 1 (coarse 120ms): locate the 1-second rollover phase
    s0, t0, t1 = await get_ka_server_utc(page)
    samples.append((s0, t0, t1))
    last_s = s0
    for _ in range(12):
        await asyncio.sleep(0.12)
        s, a, b = await get_ka_server_utc(page)
        samples.append((s, a, b))
        if s > last_s:
            last_s = s
            break

    # Rounds 2..rounds (fine 20ms): probe only the ~140ms window around the predicted rollover
    for _ in range(max(0, rounds - 1)):
        est_offset, _ = refine_offset_bounds(samples)
        next_sec = last_s + 1.0
        wake_local = next_sec - est_offset - 0.12
        sleep_s = wake_local - time.time()
        if sleep_s > 0:
            await asyncio.sleep(sleep_s)
        for _ in range(15):
            s, a, b = await get_ka_server_utc(page)
            samples.append((s, a, b))
            if s >= next_sec:
                last_s = s
                break
            await asyncio.sleep(0.02)

    return refine_offset_bounds(samples)


async def wait_until_server_time(page, target_hms: str, log_path: Path | None) -> float:
    """Wait until Korean Air server KST reaches target_hms (e.g. 09:00:00). Returns (server_utc - local_utc) offset."""
    hh, mm, ss = parse_hms(target_hms)
    offset, err_s = await sync_server_offset(page, rounds=2)
    server_now = datetime.fromtimestamp(time.time() + offset, tz=KST)
    target_dt = server_now.replace(hour=hh, minute=mm, second=ss, microsecond=0)
    rem = target_dt.timestamp() - (time.time() + offset)

    if rem <= 0:
        log_line(
            f"[3.5/5] 대한항공 서버시간 {server_now.strftime('%H:%M:%S')} (offset={offset:+.3f}s ±{err_s*1000:.0f}ms) "
            f"이미 {target_hms} 경과, 즉시 검색 시작",
            log_path,
        )
        return offset

    log_line(
        f"[3.5/5] 대한항공 서버시간 {server_now.strftime('%H:%M:%S')} (offset={offset:+.3f}s ±{err_s*1000:.0f}ms), "
        f"{target_hms} KST까지 {rem:.1f}초 대기",
        log_path,
    )
    if rem > 1200:
        log_line("[WARN] 대기 20분 초과: 08:55~08:57 실행 권장 (세션 만료 위험)", log_path)

    target_ts = target_dt.timestamp()
    while True:
        rem = target_ts - (time.time() + offset)
        if rem <= 12.0:
            break
        await asyncio.sleep(min(30.0, rem - 10.0))

    # Final 3-round precision sync ~10s before target (also keeps session warm)
    offset, err_s = await sync_server_offset(page, rounds=3)
    rem = target_ts - (time.time() + offset)
    if rem > 0:
        mono_target = time.perf_counter() + rem
        log_line(
            f"[3.5/5] 최종 동기화 완료 (offset={offset:+.3f}s ±{err_s*1000:.0f}ms), {rem:.3f}초 후 발사",
            log_path,
        )
        if rem > 0.06:
            await asyncio.sleep(rem - 0.05)
        while time.perf_counter() < mono_target:
            pass

    fired_kst = datetime.fromtimestamp(time.time() + offset, tz=KST)
    log_line(f"[3.5/5] 대한항공 서버시간 {fired_kst.strftime('%H:%M:%S.%f')[:-3]} KST 도달, 검색 시작", log_path)
    return offset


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


async def dismiss_cookie_banner(page, timeout_ms: int = 5000):
    cookie_btn = page.get_by_role("button", name="모든 쿠키 허용")
    try:
        await cookie_btn.wait_for(state="visible", timeout=timeout_ms)
        await cookie_btn.click()
        await page.wait_for_timeout(300)
    except Exception:
        pass


async def step1_login(page):
    """Step 1: Open Korean Air home, dismiss cookie banner, log in and verify session."""
    if not DEFAULT_ID or not DEFAULT_PW:
        raise AbortScanError("KA_ID/KA_PW missing in .env")

    await page.goto(KA_HOME, wait_until="domcontentloaded", timeout=45000)
    await page.wait_for_timeout(2000)
    await dismiss_cookie_banner(page, timeout_ms=5000)

    if await check_signed_in(page):
        return

    mileage_btn = page.get_by_role("button", name="마일리지 예매")
    await mileage_btn.wait_for(state="visible", timeout=20000)
    await mileage_btn.click()
    await page.wait_for_timeout(700)

    dlg = page.locator(".dialog.-login.-active")
    await dlg.wait_for(state="visible", timeout=10000)
    await dlg.get_by_role("textbox", name=re.compile(r"아이디")).fill(DEFAULT_ID)
    await dlg.get_by_role("textbox", name=re.compile(r"비밀번호")).fill(DEFAULT_PW)
    await dlg.get_by_role("button", name="로그인", exact=True).click()

    for _ in range(30):
        await page.wait_for_timeout(500)
        if await check_signed_in(page):
            await page.wait_for_timeout(800)
            return
    raise AbortScanError("Login verification failed (signinStatus remained false)")


async def select_datepicker_date(page, target: date, in_popup: bool):
    """Open 출발일 datepicker, navigate 2-month calendar to target, and click target day."""
    await page.get_by_role("button", name=re.compile(r"출발일")).first.click()
    await page.wait_for_timeout(300)

    scope = page.locator("#popupArea") if in_popup else page
    month_loc = scope.locator(".ui-datepicker__calendar-month-text")
    target_ym = (target.year, target.month)
    month_pat = re.compile(rf"{target.year}년\s*{target.month}월")

    for _ in range(16):
        cand = month_loc.filter(has_text=month_pat).first
        if await cand.count() > 0 and await cand.is_visible():
            break

        visible_yms = []
        for idx in range(await month_loc.count()):
            el = month_loc.nth(idx)
            if await el.is_visible():
                txt = (await el.inner_text()).strip()
                m = MONTH_RE.search(txt)
                if m:
                    visible_yms.append((int(m.group(1)), int(m.group(2))))

        if not visible_yms:
            await page.wait_for_timeout(200)
            continue

        nav_label = "지난 2달" if target_ym < min(visible_yms) else "다음 2달"
        nav_btn = scope.locator("button:visible").filter(has_text=nav_label).first
        await nav_btn.wait_for(state="visible", timeout=5000)
        await nav_btn.click()
        await page.wait_for_timeout(150)
    else:
        raise AbortScanError(f"Datepicker could not reach {target.isoformat()}")

    cal = scope.locator(".ui-datepicker__calendar").filter(
        has=page.locator(".ui-datepicker__calendar-month-text", has_text=month_pat)
    ).first
    day_cell = cal.locator("td[role='button']").filter(has_text=re.compile(rf"(?:^|\s){target.day}일,")).first
    await day_cell.wait_for(state="visible", timeout=5000)
    await day_cell.click()
    await page.wait_for_timeout(150)


async def step3_prepare_tab(page, city: str, target: date):
    """Step 3: Fill search form on home page up to right before clicking 항공편 검색."""
    await page.bring_to_front()
    await dismiss_cookie_banner(page, timeout_ms=1000)

    mileage_btn = page.get_by_role("button", name="마일리지 예매")
    await mileage_btn.wait_for(state="visible", timeout=20000)
    await mileage_btn.click()
    await page.wait_for_timeout(500)

    await page.locator("label").filter(has_text="편도").click()
    await page.wait_for_timeout(400)

    # 2nd family passenger (2 pax)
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

    # Destination
    await page.locator("button.ui-fromto__button.-order3").first.click()
    await page.wait_for_timeout(450)
    combo = page.get_by_role("combobox", name="도착지 검색")
    await combo.wait_for(state="visible", timeout=10000)
    opt = page.get_by_role("option", name=re.compile(rf"\b{re.escape(city)}\b")).first
    for attempt in range(2):
        await combo.click()
        await combo.fill("")
        await combo.press_sequentially(city, delay=60)
        try:
            await opt.wait_for(state="visible", timeout=6000)
            break
        except Exception:
            if attempt == 1:
                raise
            log_line(f"[WARN] [{CITY_NAMES.get(city, city)}] 도착지 자동완성 1차 미표시, 재입력 시도", None)
            await page.wait_for_timeout(500)
    await opt.click()
    await page.wait_for_timeout(450)

    # Departure date
    await select_datepicker_date(page, target, in_popup=True)

    # Nearby dates checkbox
    cb = page.get_by_role("checkbox", name="가까운 날짜 함께 조회").first
    if not await cb.is_checked():
        await page.get_by_text("가까운 날짜 함께 조회", exact=True).first.click()
        await page.wait_for_timeout(300)


def attach_matrix_capture(page) -> tuple[dict, object]:
    """Attach a response listener for calendarFareMatrix and return (captured_dict, handler)."""
    captured: dict = {}

    async def on_resp(resp):
        if MATRIX_API not in resp.url:
            return
        status = resp.status
        try:
            body = await resp.json()
        except Exception:
            try:
                body = {"raw": (await resp.text())[:300]}
            except Exception:
                body = {}
        captured["body"] = body
        captured["status"] = status

    page.on("response", on_resp)
    return captured, on_resp


async def collect_matrix_result(page, captured: dict, city_label: str, step: int, expect_nav: bool) -> tuple[dict, int]:
    """Wait for captured calendarFareMatrix result, abort immediately on /booking/search or HTTP != 200."""
    t_wait = time.perf_counter()
    dep_btn = page.get_by_role("button", name=re.compile(r"출발일")).first
    for _ in range(100):  # up to 20s, polling every 200ms
        if "/booking/search" in page.url:
            raise AbortScanError(f"[{city_label}] step={step} redirected to /booking/search (url={page.url})")
        if captured.get("status") and captured["status"] != 200:
            snippet = str(captured.get("body", ""))[:180]
            raise AbortScanError(f"[{city_label}] step={step} HTTP {captured['status']} body={snippet}")
        if captured.get("status") == 200:
            if not expect_nav or ("/booking/calendar-fare-bonus" in page.url and await dep_btn.is_visible()):
                break
        await page.wait_for_timeout(200)
    else:
        raise AbortScanError(
            f"[{city_label}] step={step} timed out waiting for calendar (status={captured.get('status')}, url={page.url})"
        )

    parsed = parse_matrix_prestige(captured["body"])
    if parsed["total_days"] == 0:
        snippet = str(captured.get("body", ""))[:180]
        raise AbortScanError(f"[{city_label}] step={step} empty calendar (0d, body={snippet})")
    return parsed, int((time.perf_counter() - t_wait) * 1000)


async def run(args):
    cities = [c.strip().upper() for c in args.cities.split(",") if c.strip()]
    start_date = datetime.strptime(args.date, "%Y-%m-%d").date()
    today = date.today()
    hidden = args.hidden

    run_t0 = time.perf_counter()
    log_path = Path(args.log) if args.log else None
    if log_path:
        log_path.write_text("", encoding="utf-8")
    log_line(
        f"[START] {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} date={args.date} step=-{args.step_days}d "
        f"max_steps={args.max_steps} wait_until='{args.wait_until}' cities={len(cities)} "
        f"env=(id={'ok' if DEFAULT_ID else 'no'}, pax2={'ok' if EXTRA_PAX_NAME else 'no'}, kakao='{KAKAO_ROOM}')",
        log_path,
    )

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
        "passenger_count": 2 if EXTRA_PAX_NAME else 1,
        "aborted": False,
        "abort_reason": None,
        "cities": {},
    }

    def save_results():
        if args.out:
            Path(args.out).write_text(json.dumps(out_data, ensure_ascii=False, indent=2), encoding="utf-8")

    with tempfile.TemporaryDirectory(prefix="ka_scan_10tab_", ignore_cleanup_errors=True) as tmp_profile:
        opts = dict(launch_opts, user_data_dir=tmp_profile)
        try:
            async with Stealth().use_async(async_playwright()) as p:
                ctx = await p.chromium.launch_persistent_context(**opts)
                try:
                    # 1. 로그인
                    tab0 = ctx.pages[0] if ctx.pages else await ctx.new_page()
                    await setup_viewport(ctx, tab0, hidden)
                    log_line("[1/5] 대한항공 로그인 중...", log_path)
                    await step1_login(tab0)
                    log_line("[1/5] 로그인 완료", log_path)

                    # 2. 탭 10개 생성 + 대한항공 홈페이지 이동
                    log_line(f"[2/5] 탭 {len(cities)}개 생성 및 홈페이지 이동 중...", log_path)
                    tabs = []
                    for idx, city in enumerate(cities):
                        page = tab0 if idx == 0 else await ctx.new_page()
                        if idx > 0:
                            await page.set_viewport_size({"width": 1920, "height": 1072})
                            await page.goto(KA_HOME, wait_until="domcontentloaded", timeout=45000)
                            await page.wait_for_timeout(600)
                        label = CITY_NAMES.get(city, city)
                        city_res = {
                            "city_name": label,
                            "has_prestige": False,
                            "found_at_step": None,
                            "found_range": None,
                            "prestige_dates": [],
                            "searched_steps": 0,
                            "steps": [],
                        }
                        out_data["cities"][city] = city_res
                        tabs.append({
                            "city": city,
                            "label": label,
                            "page": page,
                            "done": False,
                            "res": city_res,
                            "captured": None,
                            "handler": None,
                        })
                    log_line(f"[2/5] 탭 {len(tabs)}개 준비 완료", log_path)

                    # 3. 10개 도시 검색 클릭 직전까지 진행
                    log_line(f"[3/5] {len(tabs)}개 도시 검색 조건 입력 중 (출발일={start_date.isoformat()}, 2인)...", log_path)
                    for idx, item in enumerate(tabs, start=1):
                        t_city = time.perf_counter()
                        await step3_prepare_tab(item["page"], item["city"], start_date)
                        log_line(
                            f"[3/5] ({idx}/{len(tabs)}) {item['label']} 세팅 완료 ({time.perf_counter() - t_city:.1f}s)",
                            log_path,
                        )

                    # 3.5. 대한항공 서버시간 대기 (기본 09:00:00 KST)
                    server_offset = 0.0
                    if args.wait_until:
                        server_offset = await wait_until_server_time(tabs[0]["page"], args.wait_until, log_path)

                    def record_step(item: dict, step: int, cur: date, parsed: dict, wait_ms: int):
                        date_labels = [x["date"] for x in parsed["prestige_dates"]]
                        item["res"]["steps"].append({
                            "step": step,
                            "anchor": cur.isoformat(),
                            "range": parsed["range"],
                            "total_days": parsed["total_days"],
                            "prestige": date_labels,
                        })
                        item["res"]["searched_steps"] = step
                        flag = f"YES {date_labels}" if parsed["has_prestige"] else "NO"
                        log_line(
                            f"[STEP {step}/{args.max_steps}][{item['label']}] anchor={cur.isoformat()} "
                            f"range={parsed['range']} ({parsed['total_days']}d) wait={wait_ms}ms prestige={flag}",
                            log_path,
                        )
                        if parsed["has_prestige"]:
                            item["res"].update({
                                "has_prestige": True,
                                "found_at_step": step,
                                "found_range": parsed["range"],
                                "prestige_dates": parsed["prestige_dates"],
                            })
                            item["done"] = True
                        save_results()

                    anchors = [start_date]
                    for step in range(2, args.max_steps + 1):
                        nxt = max(today, start_date - timedelta(days=args.step_days * (step - 1)))
                        if nxt == anchors[-1]:
                            break
                        anchors.append(nxt)
                    total_steps = len(anchors)

                    first_click_time = ""
                    try:
                        # 4. 탭 10개 순회하며 1회차 검색 연속 클릭
                        t_sweep = time.perf_counter()
                        log_line(f"[4/5] 탭 {len(tabs)}개 순회 1회차 검색 연속 클릭 시작", log_path)
                        for idx, item in enumerate(tabs):
                            page = item["page"]
                            await page.bring_to_front()
                            captured, handler = attach_matrix_capture(page)
                            item["captured"], item["handler"] = captured, handler
                            if idx == 0:
                                first_click_time = datetime.fromtimestamp(
                                    time.time() + server_offset, tz=KST
                                ).strftime("%H:%M:%S.%f")[:-3]
                            await page.get_by_role("button", name="항공편 검색").first.click()
                            await page.wait_for_timeout(50)
                        log_line(
                            f"[4/5] 10개 탭 1회차 클릭 완료 (첫 클릭 서버시각={first_click_time}, 소요={int((time.perf_counter()-t_sweep)*1000)}ms)",
                            log_path,
                        )

                        # 5. 단일 루프: 직전 결과 수집 + 미발견 시 즉시 다음 달(-step_days) 검색 클릭
                        log_line(
                            f"[5/5] 단일 루프 수집+다음달(-{args.step_days}일) 조회 시작 (1~{total_steps}회차)",
                            log_path,
                        )
                        for step_idx, cur in enumerate(anchors, start=1):
                            next_cur = anchors[step_idx] if step_idx < total_steps else None
                            active = [t for t in tabs if not t["done"] and t["handler"] is not None]
                            if not active:
                                log_line("[5/5] 모든 도시 프레스티지 발견 완료, 조기 종료", log_path)
                                break

                            for item in active:
                                page = item["page"]
                                await page.bring_to_front()
                                captured, handler = item["captured"], item["handler"]
                                try:
                                    parsed, wait_ms = await collect_matrix_result(
                                        page, captured, item["label"], step=step_idx, expect_nav=(step_idx == 1)
                                    )
                                finally:
                                    page.remove_listener("response", handler)
                                    item["captured"], item["handler"] = None, None

                                record_step(item, step_idx, cur, parsed, wait_ms)

                                if not item["done"] and next_cur is not None:
                                    if "/booking/search" in page.url:
                                        raise AbortScanError(
                                            f"[{item['label']}] step={step_idx + 1} already at /booking/search"
                                        )
                                    await select_datepicker_date(page, next_cur, in_popup=False)
                                    captured2, handler2 = attach_matrix_capture(page)
                                    item["captured"], item["handler"] = captured2, handler2
                                    await page.get_by_role("button", name="항공편 검색").first.click()
                                    await page.wait_for_timeout(50)

                            if step_idx == 1:
                                send_kakao(KAKAO_ROOM, format_step1_report(tabs, start_date, first_click_time), log_path)

                        later_msg = format_later_hits_report(tabs)
                        if later_msg:
                            send_kakao(KAKAO_ROOM, later_msg, log_path)
                        else:
                            log_line("[5/5] 2~3회차 추가 프레스티지 없음 (2차 카톡 생략)", log_path)
                    finally:
                        for item in tabs:
                            if item["handler"] is not None:
                                item["page"].remove_listener("response", item["handler"])
                                item["captured"], item["handler"] = None, None
                finally:
                    await ctx.close()
        except AbortScanError as ae:
            out_data["aborted"] = True
            out_data["abort_reason"] = str(ae)
            log_line(f"[ABORT] {ae}", log_path)
            save_results()
            send_kakao(KAKAO_ROOM, f"[대한항공 조회 중단]\n사유: {ae}", log_path)
        except Exception as e:
            out_data["aborted"] = True
            out_data["abort_reason"] = f"error: {e}"
            log_line(f"[ABORT] error={e}\n{traceback.format_exc()}", log_path)
            save_results()
            send_kakao(KAKAO_ROOM, f"[대한항공 조회 중단]\n사유: {e}", log_path)

    save_results()
    if args.out:
        log_line(f"[SAVED] {args.out}", log_path)
    log_line(f"[DONE] total={time.perf_counter() - run_t0:.1f}s aborted={out_data['aborted']}", log_path)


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
    assert MONTH_RE.search("2027년\u00a0\u00a012월").groups() == ("2027", "12")
    assert parse_hms("09:00") == (9, 0, 0) and parse_hms("09:00:00") == (9, 0, 0)
    assert parsedate_to_datetime("Fri, 01 Jan 2027 00:00:00 GMT").astimezone(KST).hour == 9
    # True offset = +0.500s: probe just before rollover (t=[100.47, 100.49], s=100) and after (t=[100.51, 100.53], s=101)
    off, err = refine_offset_bounds([(100.0, 100.47, 100.49), (101.0, 100.51, 100.53)])
    assert abs(off - 0.50) < 0.001 and err <= 0.031, (off, err)
    mock_tabs = [
        {"label": "프랑크푸르트", "res": {"has_prestige": False, "found_at_step": None, "prestige_dates": [], "steps": [{"range": "2027-11-27 ~ 2027-12-27"}]}},
        {"label": "로마", "res": {"has_prestige": True, "found_at_step": 2, "prestige_dates": [{"date": "2027-11-15 (월)"}], "steps": [{"range": "2027-11-27 ~ 2027-12-27"}]}},
    ]
    step1_msg = format_step1_report(mock_tabs, date(2027, 12, 27), "09:00:00.015")
    assert step1_msg.startswith("[09:00:00.015] ") and "전 도시 프레스티지석 없음" in step1_msg
    assert "로마 (2회차): 2027-11-15 (월)" in format_later_hits_report(mock_tabs)
    print("self_check OK")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--cities", default=DEFAULT_CITIES, help="Comma-separated airport codes")
    ap.add_argument("--date", default=default_target_date(359), help="Start anchor date YYYY-MM-DD (default: today+359d so clickable before 09:00)")
    ap.add_argument("--step-days", type=int, default=30, help="Days to step backward per iteration")
    ap.add_argument("--max-steps", type=int, default=3, help="Max iterations per city (default: 3 = ~3 months)")
    ap.add_argument("--wait-until", default="09:00:00", help="Wait for KA server KST HH:MM[:SS] before Step 4 (empty to skip)")
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent / "ka_nearby_results.json"))
    ap.add_argument("--log", default=str(LOG_FILE))
    ap.add_argument("--hidden", action="store_true", help="Hide browser window off-screen")
    ap.add_argument("--self-check", action="store_true")
    cli_args = ap.parse_args()
    if cli_args.self_check:
        self_check()
    else:
        asyncio.run(run(cli_args))
