# Rubika YouTube Bot

این پروژه یک بات روبیکا با روش `getUpdates` می سازد که سه دستور اصلی را پشتیبانی می کند:

- `yt search <query>`
- `yt search -ch "channel name" -vid "video name"`
- `yt download <youtube_url>`

## قابلیت ها

- جستجوی ویدیو در یوتیوب بدون نیاز به YouTube Data API
- فیلتر کردن نتایج بر اساس نام کانال
- دانلود ویدیو با `yt-dlp`
- آپلود فایل در روبیکا با متدهای `requestSendFile` و `sendFile`
- پاسخ دهی به پیام کاربر در همان چت

## پیش نیازها

- Python 3.10+
- نصب بودن `yt-dlp`
- توکن بات روبیکا از `BotFather@`
- دسترسی سرور یا سیستم شما به اینترنت برای ارتباط با روبیکا و یوتیوب

## نصب

```bash
cd /home/arman/rubika-youtube-bot
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pip install yt-dlp
```

## اجرا

```bash
cd /home/arman/rubika-youtube-bot
export RUBIKA_BOT_TOKEN='YOUR_BOT_TOKEN'
python3 bot.py
```

در صورت نیاز می توانید این متغیرها را هم تنظیم کنید:

- `YT_DLP_BIN` : مسیر باینری `yt-dlp`
- `YOUTUBE_MAX_RESULTS` : تعداد نتیجه های هر جستجو، پیش فرض `5`
- `YOUTUBE_MAX_DOWNLOAD_MB` : سقف حجم دانلود برای ارسال به روبیکا، پیش فرض `49`
- `RUBIKA_POLL_LIMIT` : تعداد آپدیت در هر درخواست، پیش فرض `10`
- `RUBIKA_POLL_INTERVAL` : فاصله بین polling ها بر حسب ثانیه، پیش فرض `4`

## نمونه دستورها

```text
yt search python basic
yt search -ch "Jadi Mirmirani" -vid "python"
yt download https://www.youtube.com/watch?v=dQw4w9WgXcQ
```

## نکته های مهم

- طبق داکیومنتی که در `prompt.txt` وجود داشت، برای ارسال ویدیو ابتدا باید `requestSendFile` صدا زده شود، بعد فایل با `multipart/form-data` آپلود شود و در نهایت `sendFile` اجرا شود.
- محدودیت حجم فایل در داکیومنت روبیکا برای نوع `Video` برابر 50MB ذکر شده است؛ در این پروژه مقدار امن `49MB` در نظر گرفته شده است.
- اگر `yt-dlp` نصب نباشد، بات با پیام خطا راهنمایی می کند.
- برای جلوگیری از ارسال فایل های خیلی بزرگ، دانلود با `--max-filesize` محدود شده است.
