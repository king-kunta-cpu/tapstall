# Press Engine v2 (Tapstall)

Shared engine: see PRESS-DESIGN in the master workspace. Run: `python3 -m presskit --config press.json` (stdlib core; pillow+ffmpeg for video).
Video: topics with format "video" (mix content:promo:video) auto-generate free promo videos (ffmpeg/Pillow/espeak-gTTS ladder) into the catalog before posting. Rails: pixelfed, itchio. Schedule: .github/workflows/press-v2.yml (4 slots/day). Topics: see press.json topics_file. State: press-state.json (committed back by CI).
