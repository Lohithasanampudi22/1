# Lost & Found Detective - Campus Portal

A lightweight Python Flask web application for campus lost-and-found reporting, automated AI Detective matching, secret-question ownership verification, and real-time match notifications.

## Features

- **Student Authentication**: Session-based registration, login, and logout with `werkzeug.security` password hashing stored in SQLite (`database.db`).
- **Lost & Found Reporting with Photo Uploads**: Protected `/report-lost` and `/report-found` forms supporting optional image uploads (`png`, `jpg`, `jpeg`, `webp`) saved safely with timestamp prefixes under `static/uploads/`.
- **AI Detective Matching Engine**:
  - Automatically compares newly posted Lost and Found items against open opposite-type items.
  - Uses Google Gemini (`gemini-2.5-flash` via `google-genai`) when `GEMINI_API_KEY` is configured, and automatically falls back to a built-in Python keyword, sequence, location, and optional Pillow image similarity engine when no API key is set.
- **Ownership Verification & Claim Flow**: Found item reports include a private verification question and answer. When a student answers correctly (case-insensitive) on `/item/<item_id>`, the item is marked **Claimed / Verified**, the finder's contact details are revealed for pickup, and the finder is notified.
- **Match & Claim Notifications**: Navbar alerts bell and home page banner displaying unread notifications with **Mark as Read** controls.
- **Demo Seed Data**: Automatically seeds a matching Lost & Found sample pair (a Blue HydroFlask at Main Library) on startup if the `items` table is empty.
  - Demo accounts: `maya.lin@campus.edu` and `alex.rivera@campus.edu` (password: `demo1234`, sample verification answer: `Campus outdoor club`).

## Local Setup & Run

1. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
2. (Optional) Set environment variables:
   ```bash
   export SECRET_KEY="your-secret-key"
   export GEMINI_API_KEY="your-gemini-api-key"  # Optional; built-in matching works without it
   ```
3. Run the development server:
   ```bash
   python app.py
   ```
4. Open [http://127.0.0.1:8080](http://127.0.0.1:8080) in your browser.

## Deploy to Google Cloud Run

Deploy directly from source using the included `Dockerfile`:

```bash
gcloud run deploy lost-and-found-detective --source . --port 8080 --allow-unauthenticated
```

To enable Gemini multimodal matching on Cloud Run, set `GEMINI_API_KEY` (and `SECRET_KEY`) as environment variables in your Cloud Run service configuration.
