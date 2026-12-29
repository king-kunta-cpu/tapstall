# Press Engine v2 (Tapstall)

Shared engine: see PRESS-DESIGN in the master workspace. Run: `python3 -m presskit --config press.json` (stdlib only).
Rails (pixelfed, itchio) wake when their secrets exist (PIXELFED_TOKEN, ITCH_API_KEY/ITCH_USER). Schedule: .github/workflows/press-v2.yml (4 slots/day). Topics: topics.json. State: press-state.json (committed back by CI).
