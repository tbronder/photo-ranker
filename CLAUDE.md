# Photo Cleanup Project

Goal: reduce photo storage by ranking ~21,500 photos (Google Takeout export) into
retention tiers, keeping only the best and most memorable. Owner: Tyler.

## Layout

- `photos/` — all photo folders. **Only `photos/Photos from <year>/` dirs (2000–2026) are scored**;
  the other ~250 event-named folders are ignored by the ranking system.
  Google Takeout JSON sidecars accompany images (timestamps, GPS, people tags) and feed the uniqueness score.
- `photo-scoring-system.html` — the scoring rubric, **source of truth for scoring logic**.
  Human-editable; versioned via the "Algorithm version" field and git. The app parses it
  live (version, tier thresholds) and sends its text to the Claude API as the scoring prompt.
- `photo_rankings.db` — SQLite. Tables: `photos`, `scores` (append-only full history — never
  update/delete score rows; re-scores and user overrides are new rows), `batches`.
  View `latest_scores` = most recent score per photo.
- `photo-ranker/` — the webapp (see its README). Single-file stdlib Python server (`app.py`) +
  `ui.html`, Docker: `docker compose up -d --build` from that folder, UI at localhost:8080.
- `review-round1/` — static HTML review gallery from manual calibration Round 1 (historical).

## Scoring system (rubric v1.1)

- Composite = 0.7 × Quality + 0.3 × Uniqueness (each 0–10), + automatic boosts, capped at 10.
- Quality = focus/technical 40%, framing 30%, visual interest 30%.
- Tiers: T1 ≥ 7.0 (target 10–20%), T2 6.0–6.9 (20–30%), T3 < 6.0 (50–60%). T3 = deletion candidates.
- Auto +1.0 boost: high-quality portraits; airplanes as subject. +0.5–1.5 uniqueness boosts:
  rare conditions at memorable places, dramatic skies, creative framing, candid family/travel moments.
- Documents/receipts/screenshots/maintenance photos → automatic Tier 3.
- Calibration history: Round 1 (100 random photos, algo v1.0) gave 3%/52%/45%; user promoted
  8 photos to T1, which produced the v1.1 boosts and thresholds. User priorities: family
  affection moments, unique travel/weather, funny expressions, rare group shots.

## Conventions

- Every scoring event records `algo_version` (rubric version + `-api`, or `user-override`,
  or `1.0-user-r1` for early chat-based overrides). User overrides carry the reason in
  `justification` prefixed `User:`.
- Rubric edits should bump the version, add a change-log row in the HTML, and be git-committed
  (the app's Scoring tab does this automatically).
- Batch scoring includes ~10% repeats of already-scored photos; tier changes vs. prior score
  are flagged for user review (`changed` in /api/photos).
- Commit style: `Area: summary` (e.g. `Ranking: ...`, `DB: ...`, `Batch: ...`).

## Gotchas

- `ANTHROPIC_API_KEY` lives in `photo-ranker/.env` (never commit it).
- The DB is committed to git as a binary snapshot; one historical commit (pre-e6cfef7)
  contains a corrupted copy — don't restore the DB from before that commit.
- HEIC files need pillow-heif (installed in the Docker image) for thumbnailing.
- Model is selectable per batch in the UI; `SCORING_MODEL` env is only the default (claude-sonnet-5).
