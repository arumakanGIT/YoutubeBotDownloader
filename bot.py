#!/usr/bin/env python3
import argparse
import json
import logging
from logging.handlers import RotatingFileHandler
import mimetypes
import os
from pathlib import Path
import shlex
import secrets
import shutil
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional

import requests


LOGGER_NAME = "rubika_youtube_bot"
DEFAULT_STATE_FILE = "bot_state.json"
DEFAULT_LOG_FILE = "logs/bot.log"
PENDING_TTL_MINUTES = 30
DOWNLOAD_FORMAT = (
    "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/"
    "best[height<=720][ext=mp4]/best[height<=720]/best"
)


class RubikaAPIError(RuntimeError):
    pass


class YouTubeCommandError(RuntimeError):
    pass


@dataclass
class SearchFilters:
    channel: Optional[str] = None
    must_words: List[str] = field(default_factory=list)
    exclude_words: List[str] = field(default_factory=list)


@dataclass
class SearchResult:
    title: str
    channel: str
    url: str
    view_count: Optional[int]
    upload_date: Optional[str]
    duration: Optional[int]

    def format(self, index: int) -> str:
        views = f"{self.view_count:,}" if isinstance(self.view_count, int) else "نامشخص"
        upload_date = self.upload_date or "نامشخص"
        duration = format_duration(self.duration)
        return (
            f"{index}. {self.title}\n"
            f"کانال: {self.channel}\n"
            f"ویو: {views}\n"
            f"تاریخ آپلود: {upload_date}\n"
            f"مدت: {duration}\n"
            f"لینک: {self.url}"
        )


@dataclass
class VideoMetadata:
    title: str
    channel: str
    url: str
    duration: Optional[int]
    size_bytes: Optional[int]
    download_format: str

    def format_confirmation(self, token: str) -> str:
        size_text = format_size(self.size_bytes)
        duration_text = format_duration(self.duration)
        return (
            "اطلاعات ویدیو برای دانلود:\n"
            f"عنوان: {self.title}\n"
            f"کانال: {self.channel}\n"
            f"مدت: {duration_text}\n"
            f"حجم تقریبی فایل 720p: {size_text}\n"
            f"لینک: {self.url}\n\n"
            f"اگر تایید می کنید: yt confirm {token}\n"
            f"اگر منصرف شدید: yt cancel {token}"
        )


@dataclass
class PendingDownload:
    token: str
    chat_id: str
    message_id: Optional[str]
    sender_id: Optional[str]
    video_url: str
    title: str
    channel: str
    duration: Optional[int]
    size_bytes: Optional[int]
    download_format: str
    created_at: float

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "PendingDownload":
        return cls(**payload)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def is_expired(self) -> bool:
        age_limit = timedelta(minutes=PENDING_TTL_MINUTES)
        return datetime.utcnow() - datetime.utcfromtimestamp(self.created_at) > age_limit


class PersistentState:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.offset_id: Optional[str] = None
        self.pending_downloads: Dict[str, PendingDownload] = {}
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            logging.getLogger(LOGGER_NAME).exception("Failed to load state file: %s", self.path)
            return

        self.offset_id = payload.get("offset_id")
        raw_pending = payload.get("pending_downloads") or {}
        for token, item in raw_pending.items():
            try:
                pending = PendingDownload.from_dict(item)
            except TypeError:
                logging.getLogger(LOGGER_NAME).warning("Invalid pending download entry ignored: %s", token)
                continue
            if not pending.is_expired():
                self.pending_downloads[token] = pending

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "offset_id": self.offset_id,
            "pending_downloads": {
                token: item.to_dict()
                for token, item in self.pending_downloads.items()
                if not item.is_expired()
            },
        }
        temp_path = self.path.with_suffix(".tmp")
        temp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temp_path.replace(self.path)

    def set_offset(self, offset_id: Optional[str]) -> None:
        self.offset_id = offset_id
        self.save()

    def add_pending(self, pending: PendingDownload) -> None:
        self.pending_downloads[pending.token] = pending
        self.save()

    def pop_pending(self, token: str) -> Optional[PendingDownload]:
        pending = self.pending_downloads.pop(token, None)
        self.save()
        return pending

    def get_pending(self, token: str) -> Optional[PendingDownload]:
        pending = self.pending_downloads.get(token)
        if pending and pending.is_expired():
            self.pending_downloads.pop(token, None)
            self.save()
            return None
        return pending

    def prune(self) -> None:
        expired_tokens = [token for token, item in self.pending_downloads.items() if item.is_expired()]
        for token in expired_tokens:
            self.pending_downloads.pop(token, None)
        if expired_tokens:
            self.save()


class RubikaClient:
    def __init__(self, token: str, timeout: int = 60, admin_chat_id: Optional[str] = None) -> None:
        self.base_url = f"https://botapi.rubika.ir/v3/{token}"
        self.timeout = timeout
        self.admin_chat_id = admin_chat_id
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "rubika-youtube-bot/2.0"})
        self.logger = logging.getLogger(LOGGER_NAME)

    def _extract_data(self, payload: Any) -> Any:
        if isinstance(payload, dict):
            for flag in ("ok", "success", "status"):
                if flag in payload and payload[flag] in (False, "ERROR", "error"):
                    raise RubikaAPIError(payload.get("description") or payload.get("message") or str(payload))
            for key in ("data", "result"):
                if key in payload:
                    return payload[key]
        return payload

    def _call(self, method: str, payload: Optional[Dict[str, Any]] = None) -> Any:
        url = f"{self.base_url}/{method}"
        safe_payload = payload or {}
        self.logger.debug("Rubika request %s payload=%s", method, safe_payload)
        try:
            response = self.session.post(url, json=safe_payload, timeout=self.timeout)
            response.raise_for_status()
            data = response.json()
        except requests.RequestException as exc:
            raise RubikaAPIError(f"Rubika API network error in {method}: {exc}") from exc
        except ValueError as exc:
            raise RubikaAPIError(f"Rubika API returned invalid JSON in {method}") from exc

        extracted = self._extract_data(data)
        self.logger.debug("Rubika response %s body=%s", method, extracted)
        return extracted

    def get_updates(self, offset_id: Optional[str] = None, limit: int = 10) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"limit": limit}
        if offset_id:
            payload["offset_id"] = offset_id
        data = self._call("getUpdates", payload)
        if not isinstance(data, dict):
            raise RubikaAPIError(f"Unexpected getUpdates payload: {data!r}")
        return data

    def send_message(self, chat_id: str, text: str, reply_to_message_id: Optional[str] = None) -> Any:
        payload: Dict[str, Any] = {"chat_id": chat_id, "text": text}
        if reply_to_message_id:
            payload["reply_to_message_id"] = reply_to_message_id
        return self._call("sendMessage", payload)

    def request_send_file(self, file_type: str) -> str:
        data = self._call("requestSendFile", {"type": file_type})
        if not isinstance(data, dict) or "upload_url" not in data:
            raise RubikaAPIError(f"requestSendFile did not return upload_url: {data!r}")
        return data["upload_url"]

    def upload_file(self, upload_url: str, path: Path) -> str:
        mime_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        self.logger.info("Uploading file to Rubika path=%s size=%s", path, format_size(path.stat().st_size))
        with path.open("rb") as handle:
            try:
                response = self.session.post(
                    upload_url,
                    files={"file": (path.name, handle, mime_type)},
                    timeout=self.timeout,
                )
                response.raise_for_status()
                data = self._extract_data(response.json())
            except requests.RequestException as exc:
                raise RubikaAPIError(f"File upload failed: {exc}") from exc
            except ValueError as exc:
                raise RubikaAPIError("Upload response is not valid JSON") from exc
        if not isinstance(data, dict) or "file_id" not in data:
            raise RubikaAPIError(f"Upload did not return file_id: {data!r}")
        return data["file_id"]

    def send_file(
        self,
        chat_id: str,
        file_id: str,
        text: Optional[str] = None,
        reply_to_message_id: Optional[str] = None,
    ) -> Any:
        payload: Dict[str, Any] = {"chat_id": chat_id, "file_id": file_id}
        if text:
            payload["text"] = text
        if reply_to_message_id:
            payload["reply_to_message_id"] = reply_to_message_id
        return self._call("sendFile", payload)

    def notify_admin(self, text: str) -> None:
        if not self.admin_chat_id:
            return
        try:
            self.send_message(self.admin_chat_id, text)
        except Exception:
            self.logger.exception("Failed to send admin notification")


class YouTubeService:
    def __init__(self, yt_dlp_binary: str = "yt-dlp", max_results: int = 5) -> None:
        self.yt_dlp_binary = yt_dlp_binary
        self.max_results = max_results
        self.logger = logging.getLogger(LOGGER_NAME)

    def ensure_ready(self) -> None:
        try:
            subprocess.run(
                [self.yt_dlp_binary, "--version"],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except FileNotFoundError as exc:
            raise YouTubeCommandError("ابزار yt-dlp روی سیستم نصب نیست. ابتدا آن را نصب کنید.") from exc
        except subprocess.CalledProcessError as exc:
            raise YouTubeCommandError("اجرای yt-dlp با خطا مواجه شد.") from exc

    def search(self, query: str, filters: SearchFilters, limit: Optional[int] = None) -> List[SearchResult]:
        result_limit = limit or self.max_results
        search_query = build_search_query(query, filters)
        fetch_limit = max(result_limit * 4, 10) if filters.channel or filters.must_words or filters.exclude_words else result_limit
        data = self._run_json([f"ytsearch{fetch_limit}:{search_query}"])
        entries = data.get("entries") or []
        results = [self._entry_to_result(entry) for entry in entries if entry]
        return self._apply_filters(results, filters)[:result_limit]

    def fetch_video_metadata(self, video_url: str) -> VideoMetadata:
        data = self._run_json([video_url])
        formats = data.get("formats") or []
        size_bytes = estimate_download_size(formats)
        return VideoMetadata(
            title=data.get("title") or "بدون عنوان",
            channel=data.get("channel") or data.get("uploader") or "نامشخص",
            url=data.get("webpage_url") or video_url,
            duration=data.get("duration"),
            size_bytes=size_bytes,
            download_format=DOWNLOAD_FORMAT,
        )

    def download(self, video_url: str, output_dir: Path, download_format: str = DOWNLOAD_FORMAT) -> Path:
        output_template = output_dir / "%(title).120B [%(id)s].%(ext)s"
        cmd = [
            self.yt_dlp_binary,
            "--no-playlist",
            "--restrict-filenames",
            "--merge-output-format",
            "mp4",
            "-f",
            download_format,
            "-o",
            str(output_template),
            video_url,
        ]
        self.logger.info("Downloading video from %s with format=%s", video_url, download_format)
        completed = subprocess.run(cmd, capture_output=True, text=True)
        if completed.returncode != 0:
            stderr = completed.stderr.strip() or completed.stdout.strip() or "unknown error"
            raise YouTubeCommandError(f"دانلود ویدیو ناموفق بود: {stderr}")

        files = sorted(output_dir.glob("*"), key=lambda item: item.stat().st_mtime, reverse=True)
        if not files:
            raise YouTubeCommandError("فایل دانلودشده پیدا نشد.")
        return files[0]

    def _run_json(self, extra_args: List[str]) -> Dict[str, Any]:
        cmd = [self.yt_dlp_binary, "--dump-single-json", "--no-warnings", "--skip-download", *extra_args]
        self.logger.debug("Running yt-dlp command: %s", cmd)
        completed = subprocess.run(cmd, capture_output=True, text=True)
        if completed.returncode != 0:
            stderr = completed.stderr.strip() or completed.stdout.strip() or "unknown error"
            raise YouTubeCommandError(f"درخواست yt-dlp ناموفق بود: {stderr}")
        try:
            return json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            raise YouTubeCommandError("خروجی yt-dlp قابل پردازش نیست.") from exc

    def _apply_filters(self, results: List[SearchResult], filters: SearchFilters) -> List[SearchResult]:
        filtered = results
        if filters.channel:
            expected_channel = normalize_text(filters.channel)
            filtered = [item for item in filtered if expected_channel in normalize_text(item.channel)]
        if filters.must_words:
            filtered = [
                item for item in filtered
                if all(word in normalize_text(f"{item.title} {item.channel}") for word in filters.must_words)
            ]
        if filters.exclude_words:
            filtered = [
                item for item in filtered
                if all(word not in normalize_text(f"{item.title} {item.channel}") for word in filters.exclude_words)
            ]
        return filtered

    def _entry_to_result(self, entry: Dict[str, Any]) -> SearchResult:
        return SearchResult(
            title=entry.get("title") or "بدون عنوان",
            channel=entry.get("channel") or entry.get("uploader") or "نامشخص",
            url=entry.get("webpage_url") or entry.get("url") or "",
            view_count=entry.get("view_count"),
            upload_date=format_upload_date(entry.get("upload_date")),
            duration=entry.get("duration"),
        )


class RubikaYouTubeBot:
    def __init__(
        self,
        client: RubikaClient,
        youtube: YouTubeService,
        state: PersistentState,
        poll_limit: int = 10,
        poll_interval: int = 4,
    ) -> None:
        self.client = client
        self.youtube = youtube
        self.state = state
        self.poll_limit = poll_limit
        self.poll_interval = poll_interval
        self.logger = logging.getLogger(LOGGER_NAME)
        self.current_chat_id: Optional[str] = None
        self.current_message_id: Optional[str] = None
        self.current_sender_id: Optional[str] = None

    def run(self) -> None:
        self.youtube.ensure_ready()
        self.logger.info("Bot is running with offset_id=%s", self.state.offset_id)
        while True:
            try:
                self.state.prune()
                batch = self.client.get_updates(offset_id=self.state.offset_id, limit=self.poll_limit)
                updates = batch.get("updates") or []
                next_offset_id = batch.get("next_offset_id", self.state.offset_id)
                if next_offset_id != self.state.offset_id:
                    self.state.set_offset(next_offset_id)
                for update in updates:
                    self.handle_update(update)
                if not updates:
                    time.sleep(self.poll_interval)
            except KeyboardInterrupt:
                self.logger.info("Bot stopped by user")
                return
            except Exception as exc:
                self.logger.exception("Unhandled error in polling loop")
                self.client.notify_admin(short_error_report("polling_loop", exc))
                time.sleep(self.poll_interval)

    def handle_update(self, update: Dict[str, Any]) -> None:
        update_type = update.get("type")
        if update_type != "NewMessage":
            self.logger.debug("Ignored update type=%s", update_type)
            return

        message = update.get("new_message") or {}
        if message.get("sender_type") == "Bot":
            return

        text = (message.get("text") or "").strip()
        if not text.lower().startswith("yt"):
            return

        chat_id = update.get("chat_id")
        if not chat_id:
            self.logger.warning("Received message without chat_id: %s", update)
            return

        self.current_chat_id = chat_id
        self.current_message_id = message.get("message_id")
        self.current_sender_id = message.get("sender_id")
        self.logger.info(
            "Received command chat_id=%s sender_id=%s text=%s",
            chat_id,
            self.current_sender_id,
            text,
        )
        try:
            reply = self.process_command(text)
            if reply:
                self.client.send_message(chat_id, reply, reply_to_message_id=self.current_message_id)
        except YouTubeCommandError as exc:
            self.logger.warning("Command error chat_id=%s text=%s error=%s", chat_id, text, exc)
            self.client.send_message(chat_id, f"خطا: {exc}", reply_to_message_id=self.current_message_id)
        except Exception as exc:
            self.logger.exception("Command failed chat_id=%s text=%s", chat_id, text)
            self.client.send_message(
                chat_id,
                "خطای غیرمنتظره رخ داد. جزییات برای بررسی لاگ شد.",
                reply_to_message_id=self.current_message_id,
            )
            self.client.notify_admin(short_error_report("command", exc, chat_id=chat_id, text=text))
        finally:
            self.current_chat_id = None
            self.current_message_id = None
            self.current_sender_id = None

    def process_command(self, text: str) -> Optional[str]:
        tokens = shlex.split(text)
        if len(tokens) == 1:
            return help_text()

        command = tokens[1].lower()
        if command == "help":
            return help_text()
        if command == "search":
            return self._handle_search(text)
        if command == "download":
            return self._handle_prepare_download(text)
        if command == "confirm":
            return self._handle_confirm(text)
        if command == "cancel":
            return self._handle_cancel(text)
        return help_text()

    def _handle_search(self, text: str) -> str:
        parser = argparse.ArgumentParser(add_help=False)
        parser.add_argument("yt")
        parser.add_argument("command")
        parser.add_argument("query", nargs="+")
        parser.add_argument("-ch", "--channel")
        parser.add_argument("-must", "--must", action="append", default=[])
        parser.add_argument("-not", "--exclude", action="append", default=[])
        try:
            args = parser.parse_args(shlex.split(text))
        except SystemExit as exc:
            raise YouTubeCommandError(
                "فرمت صحیح: yt search <query> [--channel NAME] [--must WORD] [--exclude WORD]"
            ) from exc

        query = " ".join(args.query).strip()
        filters = SearchFilters(
            channel=args.channel,
            must_words=[normalize_text(item) for item in args.must],
            exclude_words=[normalize_text(item) for item in args.exclude],
        )
        results = self.youtube.search(query, filters=filters, limit=self.youtube.max_results)
        if not results:
            return "نتیجه ای برای این جستجو پیدا نشد."

        header_parts = [f"نتایج جستجو برای: {query}"]
        if args.channel:
            header_parts.append(f"کانال: {args.channel}")
        if args.must:
            header_parts.append(f"باید شامل: {', '.join(args.must)}")
        if args.exclude:
            header_parts.append(f"نباید شامل: {', '.join(args.exclude)}")
        return join_result_blocks(" | ".join(header_parts), results)

    def _handle_prepare_download(self, text: str) -> str:
        parser = argparse.ArgumentParser(add_help=False)
        parser.add_argument("yt")
        parser.add_argument("command")
        parser.add_argument("video_url")
        try:
            args = parser.parse_args(shlex.split(text))
        except SystemExit as exc:
            raise YouTubeCommandError("فرمت صحیح: yt download <video_url>") from exc

        metadata = self.youtube.fetch_video_metadata(args.video_url)
        pending = PendingDownload(
            token=secrets.token_hex(4),
            chat_id=self._chat_id_from_context(),
            message_id=self._message_id_from_context(),
            sender_id=self.current_sender_id,
            video_url=metadata.url,
            title=metadata.title,
            channel=metadata.channel,
            duration=metadata.duration,
            size_bytes=metadata.size_bytes,
            download_format=metadata.download_format,
            created_at=time.time(),
        )
        self.state.add_pending(pending)
        self.logger.info(
            "Prepared download token=%s chat_id=%s url=%s size=%s",
            pending.token,
            pending.chat_id,
            pending.video_url,
            format_size(pending.size_bytes),
        )
        return VideoMetadata(
            title=pending.title,
            channel=pending.channel,
            url=pending.video_url,
            duration=pending.duration,
            size_bytes=pending.size_bytes,
            download_format=pending.download_format,
        ).format_confirmation(pending.token)

    def _handle_confirm(self, text: str) -> Optional[str]:
        parser = argparse.ArgumentParser(add_help=False)
        parser.add_argument("yt")
        parser.add_argument("command")
        parser.add_argument("token")
        try:
            args = parser.parse_args(shlex.split(text))
        except SystemExit as exc:
            raise YouTubeCommandError("فرمت صحیح: yt confirm <token>") from exc

        pending = self.state.get_pending(args.token)
        if not pending:
            raise YouTubeCommandError("درخواست دانلود پیدا نشد یا منقضی شده است.")
        if pending.chat_id != self._chat_id_from_context():
            raise YouTubeCommandError("این درخواست دانلود مربوط به این چت نیست.")
        if pending.sender_id and pending.sender_id != self.current_sender_id:
            raise YouTubeCommandError("فقط همان کاربری که درخواست را ساخته می تواند آن را تایید کند.")

        self.client.send_message(
            pending.chat_id,
            f"دانلود شروع شد. حجم تقریبی فایل: {format_size(pending.size_bytes)}",
            reply_to_message_id=pending.message_id,
        )
        self.logger.info("Confirmed download token=%s chat_id=%s url=%s", pending.token, pending.chat_id, pending.video_url)

        with tempfile.TemporaryDirectory(prefix="rubika-yt-") as tmp_dir:
            file_path: Optional[Path] = None
            try:
                file_path = self.youtube.download(pending.video_url, Path(tmp_dir), pending.download_format)
                upload_url = self.client.request_send_file("Video")
                file_id = self.client.upload_file(upload_url, file_path)
                self.client.send_file(
                    chat_id=pending.chat_id,
                    file_id=file_id,
                    text=f"ویدیوی دانلود شده: {pending.title}",
                    reply_to_message_id=pending.message_id,
                )
                self.logger.info(
                    "Video sent successfully token=%s chat_id=%s path=%s size=%s",
                    pending.token,
                    pending.chat_id,
                    file_path,
                    format_size(file_path.stat().st_size),
                )
            finally:
                if file_path and file_path.exists():
                    try:
                        os.remove(file_path)
                        self.logger.info("Temporary file removed path=%s", file_path)
                    except OSError:
                        self.logger.exception("Failed to remove temporary file path=%s", file_path)

        self.state.pop_pending(args.token)
        return "ویدیو با موفقیت ارسال شد و فایل موقت از سرور حذف شد."

    def _handle_cancel(self, text: str) -> str:
        parser = argparse.ArgumentParser(add_help=False)
        parser.add_argument("yt")
        parser.add_argument("command")
        parser.add_argument("token")
        try:
            args = parser.parse_args(shlex.split(text))
        except SystemExit as exc:
            raise YouTubeCommandError("فرمت صحیح: yt cancel <token>") from exc

        pending = self.state.get_pending(args.token)
        if not pending:
            raise YouTubeCommandError("درخواست دانلود پیدا نشد یا قبلا منقضی شده است.")
        if pending.chat_id != self._chat_id_from_context():
            raise YouTubeCommandError("این درخواست دانلود مربوط به این چت نیست.")
        self.state.pop_pending(args.token)
        self.logger.info("Cancelled download token=%s chat_id=%s", args.token, pending.chat_id)
        return "درخواست دانلود لغو شد."

    def _chat_id_from_context(self) -> str:
        if not self.current_chat_id:
            raise YouTubeCommandError("شناسه چت در دسترس نیست.")
        return self.current_chat_id

    def _message_id_from_context(self) -> Optional[str]:
        return self.current_message_id


def build_logger(log_level: str, log_file: Path) -> logging.Logger:
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(getattr(logging, log_level.upper(), logging.INFO))
    logger.handlers.clear()

    formatter = logging.Formatter(
        "%(asctime)s | %(levelname)s | %(name)s | %(funcName)s:%(lineno)d | %(message)s"
    )

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)

    log_file.parent.mkdir(parents=True, exist_ok=True)
    file_handler = RotatingFileHandler(log_file, maxBytes=2 * 1024 * 1024, backupCount=5, encoding="utf-8")
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    logger.propagate = False
    return logger


def build_search_query(query: str, filters: SearchFilters) -> str:
    parts = [query]
    if filters.channel:
        parts.append(filters.channel)
    for word in filters.must_words:
        parts.append(word)
    for word in filters.exclude_words:
        parts.append(f"-{word}")
    return " ".join(part for part in parts if part)


def estimate_download_size(formats: Iterable[Dict[str, Any]]) -> Optional[int]:
    best_video = None
    best_audio = None
    for fmt in formats:
        height = fmt.get("height") or 0
        size = fmt.get("filesize") or fmt.get("filesize_approx")
        if fmt.get("vcodec") not in (None, "none") and height <= 720:
            if not best_video or height > (best_video.get("height") or 0):
                best_video = fmt
        if fmt.get("acodec") not in (None, "none") and fmt.get("vcodec") in (None, "none"):
            if not best_audio or (fmt.get("abr") or 0) > (best_audio.get("abr") or 0):
                best_audio = fmt
        if height == 720 and size:
            combined_size = size
            if fmt.get("acodec") in (None, "none") and best_audio:
                audio_size = best_audio.get("filesize") or best_audio.get("filesize_approx") or 0
                combined_size += audio_size
            return combined_size

    video_size = None
    if best_video:
        video_size = best_video.get("filesize") or best_video.get("filesize_approx")
    audio_size = None
    if best_audio:
        audio_size = best_audio.get("filesize") or best_audio.get("filesize_approx")
    if video_size and audio_size:
        return int(video_size) + int(audio_size)
    if video_size:
        return int(video_size)
    return None


def short_error_report(section: str, exc: Exception, chat_id: Optional[str] = None, text: Optional[str] = None) -> str:
    parts = [f"Error in {section}", f"type={exc.__class__.__name__}", f"message={exc}"]
    if chat_id:
        parts.append(f"chat_id={chat_id}")
    if text:
        parts.append(f"text={text[:120]}")
    return " | ".join(parts)


def normalize_text(value: str) -> str:
    return " ".join(value.lower().split())


def format_upload_date(raw_date: Optional[str]) -> Optional[str]:
    if not raw_date:
        return None
    try:
        return datetime.strptime(raw_date, "%Y%m%d").strftime("%Y-%m-%d")
    except ValueError:
        return raw_date


def format_duration(total_seconds: Optional[int]) -> str:
    if not total_seconds:
        return "نامشخص"
    minutes, seconds = divmod(total_seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def format_size(size_bytes: Optional[int]) -> str:
    if not size_bytes:
        return "نامشخص"
    value = float(size_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.2f} {unit}"
        value /= 1024
    return f"{value:.2f} TB"


def join_result_blocks(header: str, results: Iterable[SearchResult]) -> str:
    blocks = [header]
    for index, item in enumerate(results, start=1):
        blocks.append(item.format(index))
    return "\n\n".join(blocks)


def help_text() -> str:
    return (
        "دستورهای قابل پشتیبانی:\n"
        "1) yt search python basics\n"
        "2) yt search python --channel Jadi --must tutorial --exclude shorts\n"
        "3) yt download https://youtube.com/watch?v=...\n"
        "4) yt confirm <token>\n"
        "5) yt cancel <token>"
    )


def main() -> None:
    token = os.getenv("RUBIKA_BOT_TOKEN")
    if not token:
        raise SystemExit("متغیر محیطی RUBIKA_BOT_TOKEN تنظیم نشده است.")

    log_level = os.getenv("LOG_LEVEL", "INFO")
    log_file = Path(os.getenv("BOT_LOG_FILE", DEFAULT_LOG_FILE)).expanduser()
    logger = build_logger(log_level, log_file)

    yt_dlp_binary = shutil.which(os.getenv("YT_DLP_BIN", "yt-dlp")) or os.getenv("YT_DLP_BIN", "yt-dlp")
    poll_limit = int(os.getenv("RUBIKA_POLL_LIMIT", "10"))
    poll_interval = int(os.getenv("RUBIKA_POLL_INTERVAL", "4"))
    max_results = int(os.getenv("YOUTUBE_MAX_RESULTS", "5"))
    state_file = Path(os.getenv("BOT_STATE_FILE", DEFAULT_STATE_FILE)).expanduser()
    admin_chat_id = os.getenv("RUBIKA_ADMIN_CHAT_ID")

    logger.info("Starting bot state_file=%s log_file=%s yt_dlp=%s", state_file, log_file, yt_dlp_binary)

    state = PersistentState(state_file)
    client = RubikaClient(token=token, admin_chat_id=admin_chat_id)
    youtube = YouTubeService(yt_dlp_binary=yt_dlp_binary, max_results=max_results)
    bot = RubikaYouTubeBot(
        client=client,
        youtube=youtube,
        state=state,
        poll_limit=poll_limit,
        poll_interval=poll_interval,
    )
    bot.run()


if __name__ == "__main__":
    main()
