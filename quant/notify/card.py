"""Optional offline card rendering for notifications."""

import base64
import hashlib
import html
import os
import re
import secrets
from pathlib import Path
from urllib.parse import urlsplit


def dingtalk_card(title: str, body: str) -> dict | None:
    """Use only an explicitly configured, operator-hosted HTTPS directory."""
    directory = os.getenv("QUANT_NOTIFY_IMAGE_DIR")
    base = os.getenv("QUANT_NOTIFY_IMAGE_URL", "").rstrip("/")
    if not directory or not base:
        return None
    try:
        url = urlsplit(base)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username
            or url.query
            or url.fragment
            or re.search(r"[\s()]", base)
        ):
            return None
        card = image_payload(body)
        if not card:
            return None
        name = secrets.token_hex(24) + ".png"
        with (Path(directory) / name).open("xb") as file:
            file.write(base64.b64decode(card["image"]["base64"], validate=True))
        return {
            "msgtype": "markdown",
            "markdown": {"title": title or "Quant Ant", "text": f"![Quant Ant]({base}/{name})"},
        }
    except (ValueError, OSError):
        return None


def image_payload(markdown: str) -> dict | None:
    if os.getenv("QUANT_NOTIFY_IMAGE", "").lower() not in {"1", "true"} or len(markdown) > 3500:
        return None
    try:
        from playwright.sync_api import sync_playwright

        lines = []
        for line in markdown.splitlines():
            escaped = html.escape(line)
            content = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", escaped)
            tag = "h2" if line.startswith("#") else "div"
            lines.append(f"<{tag}>{content.lstrip('# ')}</{tag}>")
        with sync_playwright() as driver:
            browser = driver.chromium.launch(
                headless=True, channel=os.getenv("QUANT_BROWSER_CHANNEL") or None
            )
            try:
                page = browser.new_page(
                    viewport={"width": 760, "height": 400}, java_script_enabled=False
                )
                page.route("**/*", lambda route: route.abort())
                page.set_content(
                    "<style>body{font:20px/1.6 sans-serif;color:#152838;margin:30px;"
                    "overflow-wrap:anywhere}h2{color:#116b68}div{min-height:12px}</style>"
                    + "".join(lines)
                )
                png = page.screenshot(full_page=True)
            finally:
                browser.close()
        if len(png) > 2_000_000:
            return None
        return {
            "msgtype": "image",
            "image": {
                "base64": base64.b64encode(png).decode(),
                "md5": hashlib.md5(png, usedforsecurity=False).hexdigest(),
            },
        }
    except Exception:
        return None
