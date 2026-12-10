import argparse
import asyncio
import datetime
import math
import os
import random
import re
import shutil
import string
import subprocess
import time
import zipfile
from PIL import Image, ImageDraw, ImageFont
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.types import PeerChannel

MAX_ZIP_BYTES = 1_700_000_000  # 1.7 GB safe cap under Telegram's 2 GB limit


def parse_tg_link(link: str):
    link = link.strip().split("?")[0]
    m_priv = re.search(r"t\.me/c/(\d+)/(\d+)", link)
    if m_priv:
        return int(m_priv.group(1)), int(m_priv.group(2)), True
    m_pub = re.search(r"t\.me/([A-Za-z0-9_]+)/(\d+)", link)
    if m_pub:
        return m_pub.group(1), int(m_pub.group(2)), False
    raise ValueError("Invalid Telegram post link. Example: https://t.me/c/123456/78")


def get_duration(video_path: str) -> float:
    out = subprocess.check_output(
        [
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", video_path,
        ],
        text=True,
    ).strip()
    return float(out)


def fmt_time(sec: int) -> str:
    h = sec // 3600
    m = (sec % 3600) // 60
    s = sec % 60
    return f"{h:02d}h{m:02d}m{s:02d}s" if h > 0 else f"{m:02d}m{s:02d}s"


def make_contact_sheets(frame_records, work_dir: str, tag: str):
    if not frame_records:
        return []
    cols, rows = 5, 10
    per_sheet = cols * rows
    tw, th = 320, 180
    sheets = []

    try:
        font = ImageFont.load_default(size=18)
    except TypeError:
        font = ImageFont.load_default()

    total_sheets = math.ceil(len(frame_records) / per_sheet)
    for s_idx in range(total_sheets):
        batch = frame_records[s_idx * per_sheet : (s_idx + 1) * per_sheet]
        canvas = Image.new("RGB", (cols * tw, rows * th), (15, 15, 15))
        draw = ImageDraw.Draw(canvas)

        for i, rec in enumerate(batch):
            r, c = divmod(i, cols)
            x, y = c * tw, r * th
            with Image.open(rec["path"]) as im:
                im_thumb = im.convert("RGB").resize((tw, th), Image.Resampling.LANCZOS)
                canvas.paste(im_thumb, (x, y))
            label = f"{rec['index']:04d} | {fmt_time(rec['sec'])}"
            draw.rectangle([x, y, x + 165, y + 26], fill=(0, 0, 0))
            draw.text((x + 6, y + 4), label, fill=(255, 255, 0), font=font)

        sheet_path = os.path.join(work_dir, f"{tag}_index_sheet_{s_idx + 1}.jpg")
        canvas.save(sheet_path, "JPEG", quality=88)
        sheets.append(sheet_path)
    return sheets


def build_split_zips(ordered_files, work_dir: str, tag: str):
    zips = []
    part = 1
    current_size = 0
    zip_path = os.path.join(work_dir, f"{tag}_part{part}.zip")
    zf = zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED)

    base_ts = datetime.datetime(2026, 1, 1, 0, 0, 0).timestamp()

    for idx, fpath in enumerate(ordered_files):
        fsize = os.path.getsize(fpath)
        if current_size > 0 and current_size + fsize > MAX_ZIP_BYTES:
            zf.close()
            zips.append(zip_path)
            part += 1
            current_size = 0
            zip_path = os.path.join(work_dir, f"{tag}_part{part}.zip")
            zf = zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED)

        # +2s step preserves strict chronological order inside ZIP (DOS 2s resolution)
        ts = base_ts + (idx * 2)
        os.utime(fpath, (ts, ts))
        zf.write(fpath, arcname=os.path.basename(fpath))
        current_size += fsize

    zf.close()
    zips.append(zip_path)
    return zips


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("link", help="Telegram channel post link")
    parser.add_argument("--img-every", type=int, default=5, help="Screenshot interval (sec)")
    parser.add_argument("--clip-every", type=int, default=60, help="Clip interval (sec)")
    parser.add_argument("--clip-len", type=int, default=10, help="Clip duration (sec)")
    parser.add_argument("--tag", default="".join(random.choices(string.ascii_lowercase, k=4)))
    parser.add_argument("--png", action="store_true", help="Save PNG instead of max-quality JPG")
    args = parser.parse_args()

    api_id = int(os.environ["TG_API_ID"])
    api_hash = os.environ["TG_API_HASH"]
    session = os.environ["TG_SESSION"]

    work_dir = os.path.abspath(f"job_{args.tag}")
    raw_dir = os.path.join(work_dir, "raw")
    out_dir = os.path.join(work_dir, "out")
    os.makedirs(raw_dir, exist_ok=True)
    os.makedirs(out_dir, exist_ok=True)

    target, msg_id, is_private = parse_tg_link(args.link)
    client = TelegramClient(StringSession(session), api_id, api_hash)
    await client.start()

    try:
        if is_private:
            try:
                entity = await client.get_entity(PeerChannel(target))
            except Exception:
                await client.get_dialogs()
                entity = await client.get_entity(PeerChannel(target))
        else:
            entity = await client.get_entity(target)

        msg = await client.get_messages(entity, ids=msg_id)
        if not msg or not msg.media:
            raise RuntimeError("No video found at that Telegram link.")

        video_path = os.path.join(work_dir, "movie.mp4")
        last_pct = [-1]

        def dl_progress(cur, tot):
            if tot:
                pct = int(cur * 100 / tot)
                if pct >= last_pct[0] + 5:
                    last_pct[0] = pct
                    print(f"[Download] {pct}% ({cur // (1024*1024)}/{tot // (1024*1024)} MB)", flush=True)

        print(f"Downloading video for tag [{args.tag}]...", flush=True)
        await client.download_media(msg, file=video_path, progress_callback=dl_progress)

        duration = get_duration(video_path)
        print(f"Movie duration: {fmt_time(int(duration))}", flush=True)

        # 1. Extract screenshots in one fast FFmpeg pass
        ext = "png" if args.png else "jpg"
        frame_pattern = os.path.join(raw_dir, f"f_%06d.{ext}")
        cmd_frames = [
            "ffmpeg", "-y", "-i", video_path,
            "-vf", f"fps=1/{args.img_every}",
        ]
        if not args.png:
            cmd_frames += ["-q:v", "1"]
        cmd_frames.append(frame_pattern)

        print("Extracting screenshots...", flush=True)
        subprocess.run(cmd_frames, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)

        timeline = []
        raw_frames = sorted(f for f in os.listdir(raw_dir) if f.startswith("f_"))
        for idx, fname in enumerate(raw_frames):
            sec = idx * args.img_every
            timeline.append({
                "sec": sec,
                "kind": 1,  # 0=clip, 1=frame
                "src": os.path.join(raw_dir, fname),
                "ext": ext,
            })

        # 2. Extract 10s clips every clip_every seconds with zero quality loss
        if args.clip_every > 0 and args.clip_len > 0:
            print("Extracting lossless clips...", flush=True)
            t = 0
            c_idx = 1
            while t < duration - 1:
                c_path = os.path.join(raw_dir, f"c_{c_idx:05d}.mp4")
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-ss", str(t), "-i", video_path,
                        "-t", str(args.clip_len), "-c", "copy",
                        "-avoid_negative_ts", "make_zero", c_path,
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.STDOUT,
                )
                if os.path.exists(c_path) and os.path.getsize(c_path) > 10000:
                    timeline.append({
                        "sec": t,
                        "kind": 0,
                        "src": c_path,
                        "ext": "mp4",
                    })
                t += args.clip_every
                c_idx += 1

        # Delete source movie immediately to free disk space
        os.remove(video_path)

        # 3. Rename sequentially in strict chronological order
        timeline.sort(key=lambda x: (x["sec"], x["kind"]))
        ordered_files = []
        frame_records = []

        for seq, item in enumerate(timeline, start=1):
            new_name = f"{seq:04d}_{args.tag}_{fmt_time(item['sec'])}.{item['ext']}"
            dst = os.path.join(out_dir, new_name)
            shutil.move(item["src"], dst)
            ordered_files.append(dst)
            if item["kind"] == 1:
                frame_records.append({"index": seq, "sec": item["sec"], "path": dst})

        print(f"Created {len(ordered_files)} files. Generating visual index sheets...", flush=True)
        sheets = make_contact_sheets(frame_records, work_dir, args.tag)

        print("Packing split ZIPs (chronological timestamps preserved)...", flush=True)
        zips = build_split_zips(ordered_files, work_dir, args.tag)

        # 4. Upload index sheets & ZIPs back to the same channel (replied to movie post)
        for i, sheet in enumerate(sheets, start=1):
            print(f"Uploading index sheet {i}/{len(sheets)}...", flush=True)
            await client.send_file(
                entity,
                sheet,
                reply_to=msg_id,
                caption=f"Index Sheet {i}/{len(sheets)} | Tag: `{args.tag}`",
            )

        for i, zp in enumerate(zips, start=1):
            last_pct[0] = -1

            def ul_progress(cur, tot):
                if tot:
                    pct = int(cur * 100 / tot)
                    if pct >= last_pct[0] + 10:
                        last_pct[0] = pct
                        print(f"[Upload part {i}] {pct}%", flush=True)

            print(f"Uploading {os.path.basename(zp)}...", flush=True)
            await client.send_file(
                entity,
                zp,
                reply_to=msg_id,
                force_document=True,
                caption=f"Pack {i}/{len(zips)} | Tag: `{args.tag}` | Img: {args.img_every}s | Clip: {args.clip_len}s/{args.clip_every}s",
                progress_callback=ul_progress,
            )

        print(f"DONE! Tag [{args.tag}] uploaded to channel.", flush=True)
    finally:
        await client.disconnect()
        shutil.rmtree(work_dir, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(main())
