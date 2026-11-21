import asyncio
import base64
import ctypes
import json
import os
import shutil
import sys
import tempfile
import time
from ctypes import wintypes
from pathlib import Path
from urllib.parse import quote


VENDOR_ROOT = Path(__file__).resolve().parent / "vendor" / "douyin"
REQUIRED_COOKIES = {"ttwid", "odin_tt", "passport_csrf_token"}
LOGIN_COOKIES = {"sessionid", "sessionid_ss", "sid_guard", "sid_tt"}


def _enable_vendor():
    value = str(VENDOR_ROOT)
    if value not in sys.path:
        sys.path.insert(0, value)


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


def _blob(data):
    buffer = ctypes.create_string_buffer(data)
    return _DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte))), buffer


def _dpapi(data, protect):
    if os.name != "nt":
        raise RuntimeError("抖音登录信息只能在 Windows 上保存")
    source, source_buffer = _blob(data)
    output = _DataBlob()
    description = wintypes.LPWSTR()
    crypt32 = ctypes.windll.crypt32
    if protect:
        ok = crypt32.CryptProtectData(
            ctypes.byref(source), "LightLink Douyin Cookies", None, None, None, 0,
            ctypes.byref(output),
        )
    else:
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(source), ctypes.byref(description), None, None, None, 0,
            ctypes.byref(output),
        )
    if not ok:
        raise ctypes.WinError()
    try:
        return ctypes.string_at(output.pbData, output.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(output.pbData)
        if description:
            ctypes.windll.kernel32.LocalFree(description)
        del source_buffer


def save_cookies(path, cookies):
    payload = json.dumps(cookies, ensure_ascii=False).encode("utf-8")
    encrypted = base64.b64encode(_dpapi(payload, True)).decode("ascii")
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"douyin_cookies_dpapi": encrypted}), encoding="utf-8")


def load_cookies(path):
    target = Path(path)
    if not target.exists():
        return {}
    stored = json.loads(target.read_text(encoding="utf-8"))
    encrypted = base64.b64decode(stored["douyin_cookies_dpapi"])
    return json.loads(_dpapi(encrypted, False).decode("utf-8"))


def has_login(path):
    try:
        cookies = load_cookies(path)
    except Exception:
        return False
    return REQUIRED_COOKIES.issubset(cookies) and bool(LOGIN_COOKIES.intersection(cookies))


def _profile_dir(path):
    return Path(path).parent / "edge-profile" / "douyin"


def _persistent_context(playwright, path, proxy=""):
    profile_dir = _profile_dir(path)
    profile_dir.mkdir(parents=True, exist_ok=True)
    options = {"channel": "msedge", "headless": False}
    if proxy:
        options["proxy"] = {"server": proxy}
    return playwright.chromium.launch_persistent_context(
        user_data_dir=str(profile_dir), **options
    )


def self_test():
    _enable_vendor()
    from auth import CookieManager  # noqa: F401
    from config import ConfigLoader  # noqa: F401
    from core import DouyinAPIClient, DownloaderFactory, URLParser  # noqa: F401
    from playwright.sync_api import sync_playwright

    with tempfile.TemporaryDirectory() as directory:
        store = Path(directory) / "secrets.json"
        expected = {
            "ttwid": "test", "odin_tt": "test", "passport_csrf_token": "test",
            "sessionid": "test",
        }
        save_cookies(store, expected)
        if load_cookies(store) != expected or "ttwid" in store.read_text(encoding="utf-8"):
            raise RuntimeError("DPAPI 自检失败")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge", headless=True)
        browser.close()
    return 0


def capture_login(path, proxy="", timeout_seconds=600, status_callback=None):
    from playwright.sync_api import sync_playwright

    notify = status_callback or (lambda _message: None)
    store = Path(path)
    notify("正在打开 LightLink 专用 Edge；登录状态会保留，下次无需重复登录")
    with sync_playwright() as playwright:
        context = _persistent_context(playwright, store, proxy)
        # Migrate a still-valid login captured by older versions into the
        # persistent profile so upgrading does not force another login.
        try:
            saved = load_cookies(store)
        except Exception:
            saved = {}
        if saved:
            context.add_cookies([
                {
                    "name": name,
                    "value": value,
                    "domain": ".douyin.com",
                    "path": "/",
                    "secure": True,
                }
                for name, value in saved.items()
            ])
        page = context.new_page()
        try:
            page.goto("https://www.douyin.com/", wait_until="domcontentloaded", timeout=120000)
            deadline = time.monotonic() + timeout_seconds
            while time.monotonic() < deadline:
                cookies = {
                    item["name"]: item["value"]
                    for item in context.cookies()
                    if item.get("domain", "").endswith("douyin.com")
                }
                if REQUIRED_COOKIES.issubset(cookies) and LOGIN_COOKIES.intersection(cookies):
                    save_cookies(path, cookies)
                    notify("抖音登录信息已加密保存")
                    return len(cookies)
                page.wait_for_timeout(2000)
            raise TimeoutError("等待抖音登录超时，请重新点击“登录/更新抖音登录”")
        finally:
            context.close()


def open_keyword_search(path, keyword, proxy=""):
    from playwright.sync_api import sync_playwright

    url = "https://www.douyin.com/search/%s?type=video" % quote(keyword.strip())
    with sync_playwright() as playwright:
        context = _persistent_context(playwright, path, proxy)
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=120000)
        try:
            while context.pages:
                context.pages[0].wait_for_timeout(1000)
        except Exception:
            pass
        finally:
            context.close()


async def _download(url, output_dir, cookies, proxy):
    _enable_vendor()
    from auth import CookieManager
    from config import ConfigLoader
    from control import QueueManager, RateLimiter, RetryHandler
    from core import DouyinAPIClient, DownloaderFactory, URLParser
    from storage import FileManager
    from utils.validators import is_short_url, normalize_short_url

    config = ConfigLoader(None)
    config.update(
        path=str(output_dir), proxy=proxy or "", database=False, thread=1,
        rate_limit=1, retry_times=3, folderstyle=False,
        filename_template="{id}", cover=False, music=False, avatar=False, json=False,
        transcript={"enabled": False}, comments={"enabled": False},
        browser_fallback={"enabled": False},
    )
    cookie_manager = CookieManager()
    cookie_manager.cookies = cookies
    if not cookie_manager.validate_cookies():
        raise RuntimeError("抖音登录信息不完整，请在工具中重新登录抖音")
    async with DouyinAPIClient(cookies, proxy=proxy or "") as api_client:
        if is_short_url(url):
            url = await api_client.resolve_short_url(normalize_short_url(url))
        parsed = URLParser.parse(url) if url else None
        if not parsed:
            raise RuntimeError("Douyin Downloader 无法解析该抖音链接")
        if parsed.get("type") != "video" or not parsed.get("aweme_id"):
            raise RuntimeError("当前页面下载回退仅支持单条抖音视频链接")
        detail = await _video_detail_from_edge_page(
            url, str(parsed["aweme_id"]), cookies=cookies, proxy=proxy,
        )

        async def page_signed_detail(aweme_id, **_kwargs):
            return detail if str(aweme_id) == str(parsed["aweme_id"]) else None

        # The API client remains responsible for its established media download
        # and file validation flow. Only the gated detail lookup is sourced from
        # the authenticated Douyin page loaded in Edge.
        api_client.get_video_detail = page_signed_detail
        downloader = DownloaderFactory.create(
            parsed["type"], config, api_client, FileManager(str(output_dir)),
            cookie_manager, None, RateLimiter(max_per_second=1),
            RetryHandler(max_retries=3), QueueManager(max_workers=1),
        )
        if not downloader:
            raise RuntimeError("Douyin Downloader 不支持该链接类型")
        result = await downloader.download(parsed)
    if not result or result.success != 1:
        raise RuntimeError(
            "Douyin Downloader 未能下载该视频：抖音详情接口暂未返回有效数据，"
            "可能是临时反爬、作品不可访问或登录确已失效"
        )
    return str(parsed.get("aweme_id") or parsed.get("item_id") or parsed.get("id") or "")


async def _video_metadata(url, cookies, proxy):
    _enable_vendor()
    from core import DouyinAPIClient, URLParser
    from utils.validators import is_short_url, normalize_short_url

    async with DouyinAPIClient(cookies, proxy=proxy or "") as api_client:
        if is_short_url(url):
            url = await api_client.resolve_short_url(normalize_short_url(url))
        parsed = URLParser.parse(url) if url else None
        if not parsed or not parsed.get("aweme_id"):
            raise RuntimeError("Douyin Downloader 无法解析该抖音链接")
        detail = await _video_detail_from_edge_page(
            url, str(parsed["aweme_id"]), cookies=cookies, proxy=proxy,
        )
    if not detail:
        raise RuntimeError("抖音详情接口暂未返回有效数据")
    return {
        "video_id": str(detail.get("aweme_id") or parsed["aweme_id"]),
        "caption": (detail.get("desc") or "").strip(),
    }


async def _video_detail_from_edge_page(url, aweme_id, cookies, proxy=""):
    """Read the detail response generated by Douyin's own authenticated page.

    Douyin added page-signature checks to the detail endpoint, so the bundled
    command-line client's direct HTTP signature is no longer sufficient. This
    fallback lets the normal Edge page make its own request; it does not forge
    signatures or automate CAPTCHA challenges.
    """
    from playwright.async_api import async_playwright

    # `cookie_store` is the already-decrypted cookie dictionary. Use an isolated
    # temporary profile to avoid locking the user's persistent LightLink Edge.
    profile = Path(tempfile.mkdtemp(prefix="lightlink-douyin-page-"))
    detail_future = asyncio.get_running_loop().create_future()
    response_notes = []

    def find_detail(value):
        if isinstance(value, dict):
            if str(value.get("aweme_id") or "") == str(aweme_id) and isinstance(value.get("video"), dict):
                return value
            for item in value.values():
                found = find_detail(item)
                if found:
                    return found
        elif isinstance(value, list):
            for item in value:
                found = find_detail(item)
                if found:
                    return found
        return None

    try:
        async with async_playwright() as playwright:
            # This request only needs the browser engine to produce the page's
            # own signed detail request. Run it headlessly so normal downloads
            # do not repeatedly steal focus or open visible Edge windows.
            options = {"headless": True}
            if proxy:
                options["proxy"] = {"server": proxy}
            context = await playwright.chromium.launch_persistent_context(
                str(profile), channel="msedge", **options,
            )
            try:
                domain_cookies = [
                    {"name": str(name), "value": str(value), "domain": ".douyin.com",
                     "path": "/", "secure": True}
                    for name, value in (cookies or {}).items()
                    if name and value is not None
                ]
                if domain_cookies:
                    await context.add_cookies(domain_cookies)
                page = context.pages[0] if context.pages else await context.new_page()

                async def inspect_response(response):
                    if "/aweme/v1/web/aweme/detail/" not in response.url:
                        return
                    response_notes.append(int(response.status))
                    if response.status != 200:
                        return
                    try:
                        payload = await response.json()
                    except Exception:
                        return
                    found = find_detail(payload)
                    if found and not detail_future.done():
                        detail_future.set_result(found)

                page.on("response", lambda response: asyncio.create_task(inspect_response(response)))
                await page.goto(url, wait_until="domcontentloaded", timeout=90000)
                try:
                    detail = await asyncio.wait_for(asyncio.shield(detail_future), timeout=45)
                except asyncio.TimeoutError:
                    title = (await page.title())[:120]
                    body_text = (await page.locator("body").inner_text(timeout=5000))[:500]
                    challenge = any(term in (title + body_text).lower() for term in (
                        "验证码", "安全验证", "verify", "captcha", "访问过于频繁",
                    ))
                    if challenge:
                        try:
                            detail = await asyncio.wait_for(asyncio.shield(detail_future), timeout=120)
                            return detail
                        except asyncio.TimeoutError:
                            raise RuntimeError(
                                "抖音页面要求安全验证或当前访问受限。后台页面无法完成验证，请稍后重试，或使用工具中的“登录/更新抖音登录”刷新登录状态。"
                            )
                    if response_notes:
                        raise RuntimeError(
                            "Edge 已请求抖音作品详情，但页面未返回视频数据（HTTP %s）。"
                            % ",".join(str(code) for code in response_notes[-3:])
                        )
                    raise RuntimeError(
                        "Edge 打开了抖音作品页，但未观察到作品详情请求；请确认该链接可在浏览器中正常播放。"
                    )
                return detail
            finally:
                await context.close()
    finally:
        shutil.rmtree(profile, ignore_errors=True)


def get_video_metadata(url, cookie_store, proxy=""):
    cookies = load_cookies(cookie_store)
    if not cookies:
        raise RuntimeError("尚未登录抖音，请先在工具中点击“登录/更新抖音登录”")
    return asyncio.run(_video_metadata(url, cookies, proxy))


def download_video(url, target, cookie_store, proxy="", return_video_id=False):
    cookies = load_cookies(cookie_store)
    if not cookies:
        raise RuntimeError("尚未登录抖音，请先在工具中点击“登录/更新抖音登录”")
    output_dir = Path(target).parent / "douyin-download"
    last_error = None
    for attempt in range(3):
        if output_dir.exists():
            shutil.rmtree(output_dir)
        output_dir.mkdir(parents=True)
        try:
            video_id = asyncio.run(_download(url, output_dir, cookies, proxy))
            break
        except RuntimeError as exc:
            last_error = exc
            if "未能下载该视频" not in str(exc) or attempt == 2:
                raise
            time.sleep(2 * (attempt + 1))
    else:  # pragma: no cover - the final failed attempt raises above
        raise last_error
    videos = sorted(output_dir.rglob("*.mp4"), key=lambda item: item.stat().st_mtime, reverse=True)
    if len(videos) != 1:
        raise RuntimeError(f"Douyin Downloader 返回了 {len(videos)} 个视频，无法确定目标文件")
    if not video_id and videos[0].stem.isdigit():
        video_id = videos[0].stem
    shutil.move(str(videos[0]), str(target))
    result = Path(target)
    return (result, video_id) if return_video_id else result
