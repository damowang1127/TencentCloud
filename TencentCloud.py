"""
腾讯云 4核4G3M 轻量服务器秒杀脚本 —— 自动登录 + 自动取参 + 定时抢购

和旧版的区别：旧版要你每天去开发者工具里抄 BUSSID / ACTIVITY_ID / GOODS_ACT_ID / 场次时间。
本版这些全部自动获取：

  1) 自动登录：第一次运行会弹出 Chrome 让你扫码/登录，之后把登录态存在
     .browser_profile/ 和 cookies.json 里；以后每次运行先在后台静默刷新 Cookie，
     只有登录真的过期了才会再弹一次浏览器。
  2) 自动取参：打开活动页 → 自动拿到 activity_id → 调 API 拿到未来 7 天所有秒杀场次、
     场次 id(旧的 BUSSID)、开抢时间、商品 act_id(旧的 GOODS_ACT_ID)、地域、下单参数。
  3) 自动抢购：按服务器时间(/dianshi/get-now)对齐，提前 advance_ms 开始无阻塞并发下单。

用法：
  python TencentCloud.py --login       只登录并保存 Cookie
  python TencentCloud.py --list        列出未来 7 天场次和商品（不登录也能用）
  python TencentCloud.py --discover    自动取参并打印，不下单
  python TencentCloud.py               自动登录 + 自动取参 + 等下一场开抢
  python TencentCloud.py --time 15:00:00     只抢 15:00 那场
  python TencentCloud.py --region 1,4,8      指定地域 (1=广州 4=上海 8=北京)
  python TencentCloud.py --page <活动页URL>   指定活动页（默认自动找）

依赖：pip install aiohttp playwright
      Playwright 会直接调用本机已装的 Chrome / Edge，不需要 playwright install。
"""
import argparse
import asyncio
import json
import os
import re
import sys
import time
from datetime import datetime

import aiohttp

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
COOKIE_STATE_PATH = os.path.join(BASE_DIR, "cookies.json")
PROFILE_DIR = os.path.join(BASE_DIR, ".browser_profile")

ACT_API = "https://act-api.cloud.tencent.com"
CLOUD = "https://cloud.tencent.com"

REGION_NAME = {1: "广州", 4: "上海", 8: "北京", 16: "成都", 19: "重庆", 33: "南京"}

DEFAULT_CONFIG = {
    # 活动页；page 会 302 跳到当月真正在跑的活动页
    "activity_page": "https://cloud.tencent.com/act/pro/warmup-202606",
    # 自动发现到后会自动写回这里，一般不用手动填
    "activity_id": None,
    # 自动发现到的真实活动页地址（下单时作为 fromUrl）
    "activity_url": "",
    # 想抢的商品：product_name 精确匹配，goods_keywords 命中任意一个即可
    "goods_product": "lighthouse_v5",
    "goods_keywords": ["bundle_budget_mc_lg4_01", "4核4G3M", "4核4G"],
    # 目标地域 1=广州 4=上海 8=北京，只保留活动实际开放的
    "regions": [1],
    # 只抢某个场次 "HH:MM:SS"，None = 最近一场
    "session_time": None,
    # 提前多少毫秒开始发请求
    "advance_ms": 1500,
    # 并发派发间隔（毫秒）
    "interval_ms": 100,
    # 单场最多抢多少秒
    "max_fire_seconds": 180,
    # 手动粘贴的 Cookie（留空则用 cookies.json / 浏览器配置自动刷新出来的）
    "cookie": "",
}


_console_ready = False


def log(*args, **kwargs):
    global _console_ready
    if not _console_ready:
        _console_ready = True
        setup_console()
    try:
        print(*args, flush=True, **kwargs)
    except UnicodeEncodeError:
        # 极端情况下控制台仍然不是 UTF-8，降级成可打印字符，绝不因为日志把抢购搞崩
        text = " ".join(str(a) for a in args)
        print(text.encode("ascii", "replace").decode("ascii"), flush=True,
              end=kwargs.get("end", "\n"))


def setup_console():
    """Windows 控制台默认 GBK，输出中文/emoji 会报错，这里切成 UTF-8"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        except Exception:
            pass


# ---------------------------------------------------------------- 配置


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg.update(json.load(f) or {})
        except Exception as e:
            log(f"[!] 读取 config.json 失败，使用默认配置: {e}")
    return cfg


def save_config(cfg: dict):
    data = {k: v for k, v in cfg.items() if not k.startswith("_")}
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log(f"[!] 保存 config.json 失败: {e}")


# ---------------------------------------------------------------- 小工具


def parse_cookies(cookies_str: str) -> dict:
    cookies = {}
    for item in (cookies_str or "").split(";"):
        item = item.strip()
        if "=" in item:
            k, v = item.split("=", 1)
            cookies[k.strip()] = v.strip()
    return cookies


def compute_csrf(skey: str) -> str:
    """和网页 Eo.getCsrfCode() 完全一致的 djb2 变体"""
    if not skey:
        return ""
    n = 5381
    for ch in skey:
        n += (n << 5) + ord(ch)
    return str(2147483647 & n)


LOGIN_COOKIE_NAMES = ("skey", "uin", "p_skey", "uid", "loginType", "qcloud_uid", "qcmainCSRFToken")
PREFERRED_DOMAINS = (".cloud.tencent.com", "cloud.tencent.com", ".tencent.com", "")


def pick_login_cookies(raw_cookies) -> dict:
    """从「可能同名跨域重复」的 cookie 列表里挑出真正用于登录的那一组。

    Playwright 的 cookies() 和 storage_state 里 skey/uin 会同时出现多份
    （.cloud.tencent.com / .qcloud.com / .cloud.tencent.cn / .dnspod.cn），
    值不一定相同。简单 dict 覆盖会拿到别的域的 skey，导致服务端判成未登录。
    """
    if isinstance(raw_cookies, dict):
        entries = [{"name": k, "value": v, "domain": ""} for k, v in raw_cookies.items()]
    else:
        entries = [c for c in (raw_cookies or []) if isinstance(c, dict)]

    picked = {}
    for dom in PREFERRED_DOMAINS:
        for c in entries:
            name = c.get("name")
            if name in LOGIN_COOKIE_NAMES and name not in picked and c.get("domain", "") == dom:
                picked[name] = c.get("value", "")
        if picked.get("skey"):
            # 已经拿到首选域的 skey，补齐同一域的其它 key 就够了
            for c in entries:
                name = c.get("name")
                if name in LOGIN_COOKIE_NAMES and name not in picked and c.get("domain", "") == dom:
                    picked[name] = c.get("value", "")
            if len([n for n in picked if n in ("skey", "uin")]) == 2:
                return picked
    # 兜底：有任何 skey 就用
    for c in entries:
        if c.get("name") == "skey" and c.get("value"):
            picked["skey"] = c["value"]
            break
    for c in entries:
        if c.get("name") == "uin" and c.get("value") and "uin" not in picked:
            picked["uin"] = c["value"]
            break
    return picked


def cookies_from_state(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            state = json.load(f)
        return pick_login_cookies(state.get("cookies", []))
    except Exception:
        return {}


def ensure_playwright():
    try:
        from playwright.async_api import async_playwright  # noqa: F401
    except ImportError:
        raise RuntimeError("缺少 playwright，请先执行: pip install playwright")


async def new_browser(pw, headless=True, persistent=False, ui=False):
    """优先本机 Chrome，其次 Edge，最后 playwright 自带 chromium"""
    last = None
    for channel in ("chrome", "msedge", None):
        kw = {"headless": headless}
        if channel:
            kw["channel"] = channel
        try:
            if persistent:
                return await pw.chromium.launch_persistent_context(
                    PROFILE_DIR, viewport={"width": 1280, "height": 900},
                    locale="zh-CN", slow_mo=50 if ui else 0, **kw)
            return await pw.chromium.launch(**kw)
        except Exception as e:
            last = e
    raise RuntimeError(f"启动浏览器失败（没找到 Chrome/Edge）: {last}")


async def post(session, path, payload, cookies=None, csrf=None, timeout=15):
    headers = {"Content-Type": "application/json", "Origin": CLOUD, "Referer": CLOUD + "/"}
    if csrf:
        headers["X-Csrf-Token"] = csrf
    if cookies:
        # aiohttp 不允许 session.cookies 与请求级 cookies 同时存在，统一写进 cookie jar
        session.cookie_jar.update_cookies(cookies)
    async with session.post(ACT_API + path, json=payload, headers=headers,
                            timeout=aiohttp.ClientTimeout(total=timeout)) as r:
        return await r.json(content_type=None)


# ---------------------------------------------------------------- 服务器时间


async def sync_server_time(session) -> int:
    """返回 服务器时间 - 本地时间（毫秒）"""
    best = None
    for _ in range(6):
        t0 = time.time()
        try:
            r = await post(session, "/dianshi/get-now", {}, timeout=5)
            t1 = time.time()
            if r.get("code") == 0 and isinstance(r.get("data"), (int, float)):
                rtt = t1 - t0
                offset = r["data"] - (t0 + rtt / 2) * 1000
                if best is None or rtt < best[0]:
                    best = (rtt, offset)
        except Exception:
            pass
        await asyncio.sleep(0.05)
    return int(best[1]) if best else 0


def server_now_ms(offset_ms: int) -> float:
    return time.time() * 1000 + offset_ms


# ---------------------------------------------------------------- 登录


async def check_login(cookies, csrf) -> bool:
    """用 aiohttp 重放 Cookie 校验登录态。

    两种重放方式都试：最小集合(skey/uin/p_skey) 和 整套 Cookie。
    任意一种通过即认为有效——下单请求用的是与这里相同的方式。
    """
    if not cookies:
        return False
    attempts = []
    subset = {k: v for k, v in cookies.items()
              if k in ("skey", "uin", "p_skey", "uid") and v}
    if subset.get("skey"):
        attempts.append(subset)
    if cookies.get("skey") or cookies.get("p_skey"):
        attempts.append(dict(cookies))
    for c in attempts:
        try:
            fresh = aiohttp.ClientSession()
        except Exception:
            return False
        try:
            r = await post(fresh, "/dianshi/check-login", {}, cookies=c, csrf=csrf)
            if r.get("code") == 0:
                return True
        except Exception:
            pass
        finally:
            await fresh.close()
    return False


async def context_login_state(ctx) -> bool:
    """问服务端「登录了没」，判定方式与真正下单时完全一致。

    踩过的坑（都验证过）：
      * 页面里 fetch 跨域会被拦，不能用来判断；
      * ctx.request 直接带全部 cookie 会被判 NOT-LOGINED / CSRF-ERROR；
      * 只带 skey 不行，必须 skey + uin 一起，并带上 X-Csrf-Token。
    所以这里挑出登录用的 cookie 子集，显式构造请求。
    """
    try:
        cookies = pick_login_cookies(await ctx.cookies())
        skey = cookies.get("skey", "") or cookies.get("p_skey", "")
        if not skey or not cookies.get("uin"):
            return False
        cookie_header = "; ".join(f"{k}={v}" for k, v in cookies.items())
        r = await ctx.request.post(
            ACT_API + "/dianshi/check-login", data="{}",
            headers={
                "Content-Type": "application/json",
                "Origin": CLOUD,
                "Referer": CLOUD + "/",
                "Cookie": cookie_header,
                "X-Csrf-Token": compute_csrf(skey),
            },
            timeout=10000,
        )
        body = await r.json()
        return isinstance(body, dict) and body.get("code") == 0
    except Exception:
        return False


async def page_login_state(page) -> bool:
    """旧方式：在页面里 fetch 校验（跨域场景会失败，仅作兜底）"""
    try:
        r = await page.evaluate("""async () => {
            try {
                const r = await fetch('https://act-api.cloud.tencent.com/dianshi/check-login',
                    {method:'POST', credentials:'include',
                     headers:{'Content-Type':'application/json'}, body:'{}'});
                return await r.text();
            } catch (e) { return '{"code":"ERR","msg":"' + e + '"}'; }
        }""")
    except Exception:
        return False
    try:
        return json.loads(r).get("code") == 0
    except Exception:
        return False


async def wait_page_login(ctx, page, timeout_sec, label="登录"):
    """等真正登录成功；返回 cookie dict，超时返回 {}"""
    deadline = time.time() + timeout_sec
    last_report = 0.0
    while time.time() < deadline:
        if page.is_closed():
            log("[!] 登录窗口被关闭了")
            return {}
        if await context_login_state(ctx) or await page_login_state(page):
            return pick_login_cookies(await ctx.cookies())
        await asyncio.sleep(2)
        if time.time() - last_report > 30:
            last_report = time.time()
            left = int(deadline - time.time())
            log(f"[*] 等待{label}完成…（还剩 {left}s，浏览器窗口里完成登录后会立刻继续）")
    return {}


async def refresh_cookies_from_profile() -> dict:
    """用保存下来的浏览器配置静默刷新 Cookie，登录还有效就不用弹窗"""
    ensure_playwright()
    from playwright.async_api import async_playwright

    if not os.path.isdir(PROFILE_DIR):
        return {}
    async with async_playwright() as pw:
        try:
            ctx = await new_browser(pw, headless=True, persistent=True)
        except Exception:
            return {}
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        cookies = {}
        try:
            await page.goto(f"{CLOUD}/console/", wait_until="domcontentloaded", timeout=30000)
            await page.wait_for_timeout(2500)
            if await context_login_state(ctx):
                cookies = pick_login_cookies(await ctx.cookies())
                await ctx.storage_state(path=COOKIE_STATE_PATH)
        except Exception:
            cookies = {}
        finally:
            await ctx.close()
    return cookies


async def browser_login(timeout_sec=300) -> dict:
    """弹出浏览器让用户登录；只有页面自己确认登录成功才保存 Cookie"""
    ensure_playwright()
    from playwright.async_api import async_playwright

    log("[*] 需要登录：正在打开浏览器，请扫码或输入账号密码完成登录…")
    log("    （登录完成后停在页面即可，脚本会自己检测到并保存，然后关闭窗口）")
    async with async_playwright() as pw:
        ctx = await new_browser(pw, headless=False, persistent=True, ui=True)
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        try:
            await page.goto(f"{CLOUD}/login?s_url={CLOUD}/act/pro/double11-202611",
                            wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            log(f"[!] 打开登录页时出了点问题（可以在窗口里手动操作）: {e}")

        cookies = await wait_page_login(ctx, page, timeout_sec)
        if not cookies:
            try:
                closed = page.is_closed()
            except Exception:
                closed = True
            await ctx.close()
            if closed:
                raise RuntimeError("登录窗口被关闭，未完成登录")
            raise RuntimeError(
                "等了几分钟仍未检测到登录成功。常见原因：登录页没有走完（例如停在扫码页没确认、"
                "或账号需要短信/身份二次验证）。请重新运行，并在窗口里务必看到跳回腾讯云页面后再等脚本自动结束。")

        # 进一次活动页，让站点把该种下的 cookie 都种全，再保存
        try:
            await page.goto(f"{CLOUD}/act/pro/double11-202611",
                            wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_timeout(2500)
        except Exception:
            pass
        cookies = pick_login_cookies(await ctx.cookies())
        await ctx.storage_state(path=COOKIE_STATE_PATH)
        await ctx.close()

    log(f"[*] 登录成功，Cookie 已保存到 {os.path.basename(COOKIE_STATE_PATH)} 和浏览器配置目录")
    return cookies


async def get_cookies(session, cfg, allow_login=True) -> dict:
    """拿一份可用的 Cookie：config 粘贴 > cookies.json > 静默刷新 > 弹窗登录"""
    manual = parse_cookies(cfg.get("cookie"))
    candidates = [manual, cookies_from_state(COOKIE_STATE_PATH)]
    for c in candidates:
        skey = c.get("skey", "") or c.get("p_skey", "")
        if skey and await check_login(c, compute_csrf(skey)):
            log("[*] 登录态有效（复用已保存的 Cookie）")
            return c
    if any(c.get("skey") for c in candidates):
        log("[!] 已保存的 Cookie 已失效（登录过期）")

    log("[*] 尝试用浏览器配置静默刷新…")
    fresh = await refresh_cookies_from_profile()
    if fresh:
        log("[*] 静默刷新成功，登录态有效")
        return fresh
    if os.path.isdir(PROFILE_DIR):
        log("[!] 浏览器配置里的登录态也过期了")

    if not allow_login:
        log("[!] 未登录，且已禁用弹窗登录")
        return {}

    cookies = await browser_login()
    # 浏览器里已经确认登录成功，这里再用 aiohttp 复核一次；不通过只警告、不中断
    skey = cookies.get("skey", "")
    if await check_login(cookies, compute_csrf(skey)):
        log("[*] 新登录态校验通过")
    else:
        log("[!] 提示：浏览器里登录成功，但用 Cookie 直接请求仍被判定未登录。")
        log("    下单请求与上面的校验方式相同，可能同样会失败；如果抢购时返回 NOT-LOGINED，")
        log("    请把日志贴出来（这通常说明站点对接口请求有额外风控）。")
    return cookies


# ---------------------------------------------------------------- 自动取参


def candidate_pages(cfg) -> list:
    urls = []
    if cfg.get("activity_page"):
        urls.append(cfg["activity_page"])
    now = datetime.now()
    y, m = now.year, now.month
    months = []
    for _ in range(4):
        months.append(f"{y}{m:02d}")
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    for ym in months:
        for slug in ("warmup", "double11", "featured", "cloudproduct", "seckill"):
            urls.append(f"{CLOUD}/act/pro/{slug}-{ym}")
    seen, out = set(), []
    for u in urls:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


async def extract_activity_id(url: str):
    """打开活动页（跟随跳转），从页面里取 activityId"""
    ensure_playwright()
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        browser = await new_browser(pw, headless=True)
        ctx = await browser.new_context(locale="zh-CN")
        page = await ctx.new_page()
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_timeout(4000)
            html = await page.content()
            final_url = page.url
            ids = re.findall(r'"activityId":\s*(\d{6,})', html)
        except Exception:
            ids, final_url = [], url
        finally:
            await browser.close()

    if not ids:
        return None, final_url
    return max(set(ids), key=ids.count), final_url


async def fetch_sessions(session, activity_id) -> list:
    """未来 7 天的所有秒杀场次，按开抢时间排序

    同一个场次在不同渠道(channel_tag)下有不同的场次 id：
      * 不传 version  -> channel_tag=""            场次 id 25444 这种（旧版手抄的就是这个）
      * version=cloudproduct -> channel_tag="cloudproduct" 场次 id 25629 这种（活动页当前用的）
    活动页下单时会带上 version，所以优先用带 channel_tag 的那一份。
    """
    payload = {"activity_id": activity_id, "preview": 0,
               "seckill_type": "block", "goods_type": "goods", "days": 7}
    results = []
    for extra in ({}, {"version": "cloudproduct"}):
        body = dict(payload, **extra)
        try:
            r = await post(session, "/dianshi/query-seckill-by-date", body)
        except Exception:
            continue
        if r.get("code") == 0:
            results.append((r.get("data", {}).get("flashResult") or {}))

    merged = {}
    for flash in results:
        for day, items in flash.items():
            for it in items or []:
                start_ms, end_ms = it.get("startTime"), it.get("endTime")
                if not start_ms or not end_ms:
                    continue
                tag = it.get("channel_tag") or ""
                key = (day, start_ms)
                # 有 channel_tag 的版本覆盖空 tag 的版本
                if key in merged and tag and not merged[key]["channel_tag"]:
                    merged[key] = _norm_session(day, it, activity_id)
                elif key not in merged:
                    merged[key] = _norm_session(day, it, activity_id)

    out = list(merged.values())
    out.sort(key=lambda s: s["start_ms"])
    return out


def _norm_session(day, it, activity_id):
    return {
        "id": it.get("id"),
        "date": day,
        "start_ms": it.get("startTime"),
        "end_ms": it.get("endTime"),
        "start_time": it.get("start_time"),
        "end_time": it.get("end_time"),
        "status": it.get("dynamic_status_cn"),
        "channel_tag": it.get("channel_tag") or "",
        "activity_id": it.get("activity_id") or activity_id,
        "sales": it.get("sales") or [],
    }


def match_sale(cfg, sess):
    """在一场秒杀里找目标商品"""
    product = cfg.get("goods_product") or ""
    keywords = [k for k in (cfg.get("goods_keywords") or []) if k]
    for sale in sess["sales"]:
        if product and sale.get("product_name") != product:
            continue
        blob = json.dumps(sale, ensure_ascii=False)
        if not keywords or any(k in blob for k in keywords):
            return sale
    return None


def available_regions(cfg, sale) -> list:
    """活动实际开放的地区，再和用户配置求交集"""
    want = [int(r) for r in (cfg.get("regions") or [])]
    data = ((sale.get("regionMap") or {}).get("data")) or {}
    allowed = []
    for rows in data.values():
        for r in rows or []:
            if isinstance(r, dict) and isinstance(r.get("value"), int) and r["value"] not in allowed:
                allowed.append(r["value"])
    if not allowed:
        default_region = (sale.get("defaultGoodsParam") or {}).get("regionId")
        allowed = [default_region] if isinstance(default_region, int) else []
    if not allowed:
        return want or [1]
    if not want:
        return allowed
    return [r for r in want if r in allowed] or allowed


async def discover(session, cfg) -> dict:
    """确定 activity_id：缓存有效就用缓存，否则开浏览器去活动页找"""
    aid = cfg.get("activity_id")
    if aid:
        if await fetch_sessions(session, aid):
            log(f"[*] 使用已缓存的活动 ID: {aid}")
            return cfg
        log(f"[!] 缓存的活动 ID {aid} 已经取不到秒杀场次，重新查找…")

    tried = 0
    for url in candidate_pages(cfg):
        tried += 1
        aid, final_url = await extract_activity_id(url)
        if not aid:
            continue
        sessions = await fetch_sessions(session, aid)
        if not sessions:
            continue
        cfg["activity_id"] = aid
        cfg["activity_url"] = final_url
        save_config(cfg)
        log(f"[*] 自动找到活动 ID: {aid}")
        log(f"    活动页: {final_url}")
        log(f"    已写回 config.json，下次直接复用（期间不再开浏览器）")
        return cfg
    raise RuntimeError(f"试了 {tried} 个活动页都没找到可用活动，请用 --page 指定活动页")


# ---------------------------------------------------------------- 下单


def build_payload(cfg, sess, sale, region_id):
    goods_param = dict(sale.get("defaultGoodsParam") or {})
    goods_param["regionId"] = region_id
    payload = {
        "activity_id": sess["activity_id"],
        "agent_channel": {
            "fromChannel": "", "fromSales": "", "isAgentClient": False,
            "fromUrl": cfg.get("activity_url") or cfg.get("activity_page", ""),
        },
        # business.id 就是旧版要手抄的 BUSSID（每场的场次 id）
        "business": {"id": sess["id"], "from": "lightningDeals"},
        "goods": [{
            # act_id 就是旧版要手抄的 GOODS_ACT_ID
            "act_id": sale.get("act_id") or sale.get("goodsId"),
            # 网页端 query-price / do-goods 传的都是 productType（lighthouse_v5）
            "type": sale.get("productType") or sale.get("product_name") or goods_param.get("type"),
            "goods_param": goods_param,
        }],
        "preview": 0,
    }
    if sess.get("channel_tag"):
        payload["version"] = sess["channel_tag"]
    return payload


async def do_buy(session, payload, csrf, req_id, state, region_id):
    try:
        async with session.post(
            ACT_API + "/dianshi/do-goods", json=payload,
            headers={"X-Csrf-Token": csrf, "Content-Type": "application/json",
                     "Origin": CLOUD, "Referer": CLOUD + "/"},
            timeout=aiohttp.ClientTimeout(total=5),
        ) as resp:
            result = await resp.json(content_type=None)
    except Exception as e:
        state["errors"] += 1
        state["last"] = f"异常 {str(e)[:60]}"
        return

    code = result.get("code")
    msg = str(result.get("msg", ""))[:100]
    name = REGION_NAME.get(region_id, str(region_id))
    ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
    if code == 0:
        state["success"] = True
        state["result"] = result
        log(f"\n[{ts}] [任务#{req_id}] 🎉 抢购成功! 地域: {name}")
        log(json.dumps(result, ensure_ascii=False, indent=2))
        state["stop"].set()
    else:
        state["errors"] += 1
        state["last"] = f"code={code} {msg}"
        log(f"[{ts}] [任务#{req_id}] {name} -> code={code}  {msg}")


async def run_session(session, sess, sale, cfg, csrf, offset_ms) -> dict:
    regions = available_regions(cfg, sale)
    start_ms = sess["start_ms"]
    now_ms = server_now_ms(offset_ms)
    target_ms = start_ms - int(cfg["advance_ms"])
    if target_ms < now_ms:
        # 场次已经在进行中：立刻开抢
        target_ms = now_ms
    deadline_ms = min(sess["end_ms"], max(start_ms, now_ms) + int(cfg["max_fire_seconds"]) * 1000)

    log(f"\n{'=' * 58}")
    log(f"[*] 场次: {sess['date']} {sess['start_time']} - {sess['end_time']}   场次id(BUSSID)={sess['id']}")
    log(f"[*] 商品: {sale.get('goods_name')}")
    log(f"[*] act_id(GOODS_ACT_ID)={sale.get('act_id')}   activity_id={sess['activity_id']}")
    log(f"[*] 地域: {', '.join(REGION_NAME.get(r, str(r)) for r in regions)}")
    trigger = datetime.fromtimestamp(target_ms / 1000 + offset_ms / 1000)
    log(f"[*] 触发时间: {trigger:%H:%M:%S.%f}"[:-3] + f"（提前 {cfg['advance_ms']}ms，间隔 {cfg['interval_ms']}ms）")
    log(f"{'=' * 58}\n")

    state = {"success": False, "errors": 0, "last": "", "stop": asyncio.Event(), "requests": 0}

    while True:
        left_ms = target_ms - server_now_ms(offset_ms)
        if left_ms <= 0:
            break
        left = left_ms / 1000
        if left <= 10:
            log(f"\r[*] 倒计时: {left:.3f}s   ", end="")
            await asyncio.sleep(0.01)
        else:
            log(f"\r[*] 倒计时: {int(left)}s   ", end="")
            await asyncio.sleep(0.5)
    log(f"\n[!] 时间到，开始派发抢购请求…")

    interval = int(cfg["interval_ms"]) / 1000.0
    while not state["stop"].is_set():
        t0 = time.time()
        state["requests"] += 1
        for rid in regions:
            asyncio.create_task(do_buy(session, build_payload(cfg, sess, sale, rid),
                                       csrf, state["requests"], state, rid))
        if server_now_ms(offset_ms) >= deadline_ms:
            break
        await asyncio.sleep(max(0.0, interval - (time.time() - t0)))
    return state


# ---------------------------------------------------------------- 入口


async def list_sessions(cfg):
    async with aiohttp.ClientSession() as session:
        cfg = await discover(session, cfg)
        sessions = await fetch_sessions(session, cfg["activity_id"])
    log(f"\n[*] activity_id = {cfg['activity_id']}")
    log(f"[*] 未来 7 天共 {len(sessions)} 场")
    for s in sessions:
        hit = match_sale(cfg, s)
        log(f"  {s['date']} {s['start_time']}-{s['end_time']}  场次id={s['id']:<7} {s['status']}"
            + (f"   ✅目标商品 act_id={hit.get('act_id')}" if hit else ""))
    return cfg, sessions


async def run(args):
    cfg = load_config()
    if args.page:
        cfg["activity_page"] = args.page
        cfg["activity_id"] = None
    if args.region:
        cfg["regions"] = [int(x) for x in args.region.split(",") if x.strip()]
    if args.time:
        cfg["session_time"] = args.time

    if args.list:
        await list_sessions(cfg)
        return

    async with aiohttp.ClientSession() as session:
        cookies = await get_cookies(session, cfg, allow_login=not args.no_login)
        if args.login:
            return
        csrf = compute_csrf(cookies.get("skey", "") or cookies.get("p_skey", ""))

        cfg = await discover(session, cfg)
        sessions = await fetch_sessions(session, cfg["activity_id"])
        if not sessions:
            log("[!] 没有取到场次，可能活动已经结束，试试 --page 换活动页")
            return

        now_ms = time.time() * 1000
        pending = []
        for s in sessions:
            sale = match_sale(cfg, s)
            if sale is None or s["end_ms"] <= now_ms:
                continue
            pending.append((s, sale))
        if cfg.get("session_time"):
            pending = [(s, sale) for s, sale in pending if s["start_time"] == cfg["session_time"]]
        if not pending:
            log("[!] 未来没有符合条件（商品/场次）的秒杀，检查 goods_keywords / session_time")
            return

        log(f"[*] 锁定 {len(pending)} 场："
            + ", ".join(f"{s['date']} {s['start_time']}" for s, _ in pending))
        if args.discover:
            for s, sale in pending:
                log(f"    {s['date']} {s['start_time']} 场次id={s['id']} act_id={sale.get('act_id')} "
                    f"地域={available_regions(cfg, sale)}")
            log("[*] 仅取参模式，不下单。")
            return

        connector = aiohttp.TCPConnector(limit=500, limit_per_host=500)
        async with aiohttp.ClientSession(cookies=cookies, connector=connector) as buy_session:
            offset_ms = await sync_server_time(buy_session)
            log(f"[*] 服务器时间校准: 本地偏移 {offset_ms:+d}ms")
            for sess, sale in pending:
                state = await run_session(buy_session, sess, sale, cfg, csrf, offset_ms)
                if state["success"]:
                    log("\n[*] 抢购成功，请 60 分钟内付款，超时订单会释放。")
                    return
                log(f"[!] 本场未成功：请求 {state['requests']} 次，最后返回 {state['last'] or '无'}，继续下一场…")
        log("[*] 所有场次都结束了，未抢到。")


def cli():
    ap = argparse.ArgumentParser(description="腾讯云秒杀（自动登录 + 自动取参）")
    ap.add_argument("--login", action="store_true", help="只登录并保存 Cookie")
    ap.add_argument("--no-login", action="store_true", help="不自动弹浏览器登录")
    ap.add_argument("--list", action="store_true", help="列出未来 7 天场次（不用登录）")
    ap.add_argument("--discover", action="store_true", help="只自动取参并打印，不下单")
    ap.add_argument("--time", help='只抢这个时间开场的场次，如 "15:00:00"')
    ap.add_argument("--region", help="地域，如 1,4,8（1=广州 4=上海 8=北京）")
    ap.add_argument("--page", help="活动页地址，默认自动找")
    args = ap.parse_args()
    setup_console()
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        log("\n[*] 已手动停止。")
    except Exception as e:
        log(f"[!] 出错: {e}")
        sys.exit(1)


if __name__ == "__main__":
    cli()
