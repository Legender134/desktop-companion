# DesktopCompanion Update & Feedback Server

Zero-dependency Python 3.12 backend deployed on the Hangzhou Simple Application Server (`47.98.123.93:47635`).

## Endpoints

- `GET /health` — health check
- `GET /api/v1/update/latest` — latest release manifest (`data/releases/latest.json`)
- `GET /downloads/<filename>` — installer binary download (supports `HEAD` and `Range`)
- `POST /api/v1/feedback` — submit user feedback into SQLite (`data/feedback.db`)
- `GET /admin` — password-protected Web Admin dashboard (feedback triage, CSV export, installer upload & release publishing)

## Pack catalogs

Clients requesting `GET /api/v1/addon-packs` with `X-DesktopCompanion-Addon-Archive: 2` receive an `addon_archive_version: 2` catalog. This version supports up to 8,192 MiB compressed and expanded, 8,192 members, and 256 MiB per member. The legacy feed lists add-ons within its 2,560 MiB and 1,024-member limits. The music and HD clients retain their existing archive policies.

Unsigned pack catalogs remain the default. To provision signed catalogs, export the live JSON for `hd-packs`, `music-packs`, `pet-store`, and `addon-packs`, including both add-on variants. In a trusted offline checkout, call `shiyi_desktop_pet._catalog_signing.sign_pack_catalog(document, kind, seed_hex=seed, key_id="catalog-2026-01")` and serialize the returned envelope as JSON. Use the publisher seed corresponding to the pinned catalog key in `product.py`. Provide the seed through a protected offline input and keep it off the server. Root-relative asset URLs are portable across deployments. Sign any URL changes along with the rest of the catalog.

Set `COMPANION_SIGNED_PACK_CATALOG_DIR` to the directory of completed envelopes named `hd-packs.json`, `music-packs.json`, `pet-store.json`, `addon-packs.json`, and `addon-packs-v2.json`. The server serves those files byte for byte and returns 503 when a configured snapshot is unavailable. Coordinate archive and snapshot publication so the URLs in use continue to resolve to their signed bytes. Clients can require valid signatures by setting `DESKTOP_COMPANION_REQUIRE_SIGNED_CATALOGS=1`. A present invalid envelope is rejected in both modes.

## Common Operations (Ubuntu 24.04)

```bash
sudo systemctl status desktop-companion-server
sudo systemctl restart desktop-companion-server
sudo journalctl -u desktop-companion-server -n 50 --no-pager
```

## Backing Up Feedback Data

Feedback is stored in `/opt/desktop-companion-server/data/feedback.db` (SQLite WAL). You can also export CSV directly from the `/admin` dashboard.
