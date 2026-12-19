# By Two Hairs: Instagram posting runner (private)

Made and kept up to date by the laptop (`tools/cloud_sync.py code` in the video-gen project). Do not edit here.

- `.github/workflows/ig-post.yml` runs every day at 6:30 PM PKT and posts the day's Instagram Reel at 7:00 PM PKT.
- The week's files (package json, mp4, qc json, cover) are in the Release `posting`. `release-manifest.json` lists them.
- `output/upload/meta-log.json` is the shared posting log. The laptop and the runner both merge into it, so a part is never posted twice.
- Secrets (added by hand in Settings > Secrets and variables > Actions): `IG_TOKEN`, `IG_USER_ID`, `FB_PAGE_ID`.
- Facebook is not posted from here: Facebook publishes its own scheduled Reels.
