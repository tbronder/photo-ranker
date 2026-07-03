# Photo Ranker

Local webapp for scoring, reviewing, and ranking your photo library.

## Setup

1. Create `photo-ranker/.env` with your API key (and optional overrides):

   ```
   ANTHROPIC_API_KEY=sk-ant-...
   # SCORING_MODEL=claude-sonnet-5   # default scoring model
   # MAX_TOKENS=800                  # cap on model reply length per photo
   ```

2. Start (from the `photo-ranker` folder):

   ```
   docker compose up -d --build
   ```

3. Open http://localhost:8080

Stop with `docker compose down`.

## How it works

- The parent folder (your photo library) is mounted read-write at `/data` inside the container.
- **Scoring rubric** is read live from `photo-scoring-system.html` on every batch —
  edit that file to change scoring behavior; no code changes needed.
- **Batch tab**: choose batch size and % repeats, hit Run. Photos are sent to the
  Claude API. The model is chosen per batch in the UI (defaults to `SCORING_MODEL`
  from `.env`, or `claude-sonnet-5`). `MAX_TOKENS` (default 800) caps each reply.
  Repeats that land in a different tier than before are flagged.
- **Review tab**: filter by tier/year/confidence/tier-changed/overridden;
  promote or demote with one click (optional reason). Overrides are stored as new
  score rows — full history is preserved in `photo_rankings.db`.
- **Dashboard**: coverage per year and tier distribution vs. targets (10–20% / 20–30% / 50–60%).
- Calibration feedback export: http://localhost:8080/api/feedback.json

## Files

| File | Purpose |
|---|---|
| `../photos/` | All photo folders; only `photos/Photos from <year>/` dirs are scored |
| `../photo_rankings.db` | SQLite database: photos, full score history, batches |
| `../photo-scoring-system.html` | The scoring rubric (human-editable, versioned) |
| `../.thumbs/` | Cached thumbnails (safe to delete; regenerated) |
