# DesktopCompanion Update & Feedback Server

Zero-dependency Python 3.12 backend deployed on the Hangzhou Simple Application Server (`47.98.123.93:47635`).

## Endpoints

- `GET /health` — health check
- `GET /api/v1/update/latest` — latest release manifest (`data/releases/latest.json`)
- `GET /downloads/<filename>` — installer binary download (supports `HEAD` and `Range`)
- `POST /api/v1/feedback` — submit user feedback into SQLite (`data/feedback.db`)
- `GET /admin` — password-protected Web Admin dashboard (feedback triage, CSV export, installer upload & release publishing)

## Common Operations (Ubuntu 24.04)

```bash
sudo systemctl status desktop-companion-server
sudo systemctl restart desktop-companion-server
sudo journalctl -u desktop-companion-server -n 50 --no-pager
```

## Backing Up Feedback Data

Feedback is stored in `/opt/desktop-companion-server/data/feedback.db` (SQLite WAL). You can also export CSV directly from the `/admin` dashboard.
