"""Reconnaissance script 4: inspect media inventory, image dimensions, and video metadata via imageio-ffmpeg / pillow."""
import sqlite3
import subprocess
from pathlib import Path
import imageio_ffmpeg
from PIL import Image

DATASET = Path("dataset")


def main() -> None:
    con = sqlite3.connect(DATASET / "ads.sqlite")
    rows = con.execute("SELECT ad_id, campaign_id, brand, ad_source, media_path FROM ads ORDER BY ad_id").fetchall()
    con.close()

    img_paths = []
    vid_paths = []
    for ad_id, camp, brand, src, mp in rows:
        if not mp:
            continue
        for part in mp.splitlines():
            p = DATASET / part
            if p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}:
                img_paths.append((ad_id, camp, brand, src, p))
            elif p.suffix.lower() in {".mp4", ".mov", ".webm"}:
                vid_paths.append((ad_id, camp, brand, src, p))

    print(f"Total image entries: {len(img_paths)} (unique files: {len({p for *_, p in img_paths})})")
    print(f"Total video entries: {len(vid_paths)} (unique files: {len({p for *_, p in vid_paths})})")

    # Pick 4 representative images (including Amul storefront if present, Target/Apple, IKEA, Chagee)
    sample_imgs = []
    for kw in ["amul", "target", "ikea", "chagee"]:
        for item in img_paths:
            if kw in item[4].as_posix().lower() and item[4] not in [x[4] for x in sample_imgs]:
                sample_imgs.append(item)
                break
    for item in img_paths:
        if len(sample_imgs) >= 4:
            break
        if item[4] not in [x[4] for x in sample_imgs]:
            sample_imgs.append(item)

    print("\n--- 4 SAMPLED IMAGES ---")
    for ad_id, camp, brand, src, p in sample_imgs:
        with Image.open(p) as im:
            print(f"  {ad_id} ({brand}, {src}, {camp}): {p.as_posix()} | size={im.size} | mode={im.mode} | bytes={p.stat().st_size}")

    # Pick 2 representative videos (Starbucks + JBL or Stripe or Cursor)
    sample_vids = []
    for kw in ["starbucks", "stripe", "jbl", "cursor"]:
        for item in vid_paths:
            if kw in item[4].as_posix().lower() and item[4] not in [x[4] for x in sample_vids]:
                sample_vids.append(item)
                break
        if len(sample_vids) >= 2:
            break

    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    print(f"\nffmpeg via imageio_ffmpeg: {ffmpeg_exe}")
    print("\n--- 2 SAMPLED VIDEOS ---")
    for ad_id, camp, brand, src, p in sample_vids:
        proc = subprocess.run([ffmpeg_exe, "-i", str(p)], capture_output=True, text=True)
        info_lines = [ln.strip() for ln in proc.stderr.splitlines() if "Duration:" in ln or "Video:" in ln or "Audio:" in ln]
        print(f"  {ad_id} ({brand}, {src}, {camp}): {p.as_posix()} | bytes={p.stat().st_size}")
        for ln in info_lines:
            print(f"    {ln}")


if __name__ == "__main__":
    main()
