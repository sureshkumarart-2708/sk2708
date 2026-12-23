"""Telegram Notification Helper for Kotak Safe Auto Paper-Trade Engine.

Uses standard-library urllib.request (no extra packages needed). Never blocks
market polling and safely reports configuration/delivery status.
"""

from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent


class TelegramNotifier:
    """Sends real-time Paper-Trade entry, T1, T2, SL, and Daily Goal alerts to Telegram."""

    def __init__(
        self,
        sender_fn: Optional[Callable[[str, str, str], Tuple[bool, str]]] = None,
        photo_sender_fn: Optional[Callable[[str, str, bytes, str, str], Tuple[bool, str]]] = None,
    ) -> None:
        self._sender_fn = sender_fn
        self._photo_sender_fn = photo_sender_fn
        self._lock = threading.Lock()
        self.recent_alerts: List[dict] = []
        self.last_status: str = "Checking..."
        self._refresh_status()

    def _get_creds(self) -> Tuple[str, str]:
        load_dotenv(BASE_DIR / ".env", override=False)
        token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        return token, chat_id

    def is_configured(self) -> bool:
        token, chat_id = self._get_creds()
        return bool(token and chat_id and "your_" not in token and "your_" not in chat_id)

    def _refresh_status(self) -> None:
        self.last_status = "Telegram Ready" if self.is_configured() else "Telegram Not Linked (Set Token & Chat ID)"

    def _record_alert(self, text: str, status: str) -> None:
        with self._lock:
            self.last_status = status
            self.recent_alerts.insert(
                0,
                {
                    "time": datetime.now().strftime("%H:%M:%S"),
                    "status": status,
                    "text": text,
                },
            )
            del self.recent_alerts[25:]

    @staticmethod
    def _post_telegram(token: str, chat_id: str, text: str) -> Tuple[bool, str]:
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = json.dumps({"chat_id": chat_id, "text": text, "disable_web_page_preview": True}).encode("utf-8")
        req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                if body.get("ok"):
                    return True, "Sent to Telegram"
                return False, str(body.get("description", "Telegram API error"))
        except urllib.error.HTTPError as exc:
            return False, f"HTTP {exc.code}: {exc.reason}"
        except Exception as exc:
            return False, f"Network error: {type(exc).__name__}"

    def send_sync(self, text: str) -> Tuple[bool, str]:
        token, chat_id = self._get_creds()
        if not token or not chat_id or "your_" in token:
            msg = "Not configured (preview only)"
            self._record_alert(text, msg)
            return False, msg

        fn = self._sender_fn or self._post_telegram
        ok, detail = fn(token, chat_id, text)
        self._record_alert(text, "Delivered" if ok else f"Failed ({detail})")
        return ok, detail

    def send_async(self, text: str) -> None:
        threading.Thread(target=self.send_sync, args=(text,), daemon=True).start()

    @staticmethod
    def _post_telegram_photo(
        token: str,
        chat_id: str,
        png_bytes: bytes,
        caption: str = "",
        filename: str = "nifty_cvd_chart.png",
    ) -> Tuple[bool, str]:
        boundary = f"----AntigravityBoundary{uuid.uuid4().hex}"
        parts: List[bytes] = []

        def add_field(name: str, value: str) -> None:
            parts.append(
                (
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                    f"{value}\r\n"
                ).encode("utf-8")
            )

        add_field("chat_id", chat_id)
        if caption:
            add_field("caption", caption[:1020])
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="photo"; filename="{filename}"\r\n'
                f"Content-Type: image/png\r\n\r\n"
            ).encode("utf-8")
            + png_bytes
            + b"\r\n"
            + f"--{boundary}--\r\n".encode("utf-8")
        )
        body = b"".join(parts)
        url = f"https://api.telegram.org/bot{token}/sendPhoto"
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=14) as resp:
                res = json.loads(resp.read().decode("utf-8"))
                if res.get("ok"):
                    return True, "Chart photo sent to Telegram"
                return False, str(res.get("description", "Telegram photo API error"))
        except urllib.error.HTTPError as exc:
            return False, f"HTTP {exc.code}: {exc.reason}"
        except Exception as exc:
            return False, f"Network error: {type(exc).__name__}"

    def send_photo_sync(
        self,
        png_bytes: bytes,
        caption: str = "",
        filename: str = "nifty_cvd_chart.png",
    ) -> Tuple[bool, str]:
        token, chat_id = self._get_creds()
        if not token or not chat_id or "your_" in token:
            msg = "Not configured (preview only)"
            self._record_alert(caption or "[Chart Photo]", msg)
            return False, msg

        fn = self._photo_sender_fn or self._post_telegram_photo
        ok, detail = fn(token, chat_id, png_bytes, caption, filename)
        self._record_alert(caption or f"[Photo: {filename}]", "Delivered" if ok else f"Failed ({detail})")
        return ok, detail

    def send_photo_async(
        self,
        png_bytes: bytes,
        caption: str = "",
        filename: str = "nifty_cvd_chart.png",
    ) -> None:
        threading.Thread(
            target=self.send_photo_sync,
            args=(png_bytes, caption, filename),
            daemon=True,
        ).start()

    def start_command_listener(self, on_command_fn: Callable[[str], str], stop_event: threading.Event) -> threading.Thread:
        """Poll Bot API updates so owner can query /status, /trades, /pnl from mobile Telegram."""

        def loop() -> None:
            offset = 0
            # Drain stale updates on startup so old messages are not re-executed
            token, allowed_cid = self._get_creds()
            if token and allowed_cid:
                try:
                    url = f"https://api.telegram.org/bot{token}/getUpdates?timeout=0"
                    with urllib.request.urlopen(url, timeout=8) as r:
                        data = json.loads(r.read().decode("utf-8"))
                        res = data.get("result") or []
                        if res:
                            offset = int(res[-1]["update_id"]) + 1
                except Exception:
                    pass

            while not stop_event.is_set():
                token, allowed_cid = self._get_creds()
                if not token or not allowed_cid or "your_" in token:
                    stop_event.wait(10.0)
                    continue
                try:
                    url = f"https://api.telegram.org/bot{token}/getUpdates?timeout=15&offset={offset}"
                    with urllib.request.urlopen(url, timeout=22) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                        for upd in data.get("result") or []:
                            offset = int(upd["update_id"]) + 1
                            msg = upd.get("message") or upd.get("edited_message") or {}
                            cid = str((msg.get("chat") or {}).get("id", ""))
                            text = (msg.get("text") or "").strip()
                            if cid == allowed_cid and text:
                                reply = on_command_fn(text)
                                if reply:
                                    self.send_sync(reply)
                except Exception:
                    stop_event.wait(5.0)

        t = threading.Thread(target=loop, daemon=True)
        t.start()
        return t

    def get_summary(self) -> dict:
        with self._lock:
            return {
                "configured": self.is_configured(),
                "status": self.last_status,
                "recent_alerts": list(self.recent_alerts[:10]),
            }
