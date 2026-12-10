from datetime import datetime, timezone
from difflib import SequenceMatcher
from functools import wraps
import json
import os
import re
import sqlite3
from flask import abort, Flask, flash, g, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

try:
    from PIL import Image
except ImportError:
    Image = None

try:
    from google import genai
    from google.genai import types as genai_types
except ImportError:
    genai = None
    genai_types = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATABASE = os.environ.get("DATABASE_PATH", os.path.join(BASE_DIR, "database.db"))
UPLOAD_FOLDER = os.path.join(BASE_DIR, "static", "uploads")
ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "webp"}
MATCH_THRESHOLD = 60
ITEM_CATEGORIES = [
    "Electronics",
    "Bottles & Bags",
    "Keys & IDs",
    "Wallets & Cards",
    "Books",
    "Other",
]

STOP_WORDS = {
    "a", "an", "the", "and", "or", "but", "in", "on", "at", "to", "for", "of",
    "with", "by", "from", "near", "around", "is", "was", "are", "were", "be",
    "been", "my", "our", "your", "this", "that", "it", "its", "item", "lost",
    "found", "color", "colored", "inside", "outside", "floor", "room",
}

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-key-change-in-production")
app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER
app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024  # 10 MB upload limit

os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)


def get_db():
    """Return a per-request SQLite connection with row access by column name."""
    if "db" not in g:
        conn = sqlite3.connect(DATABASE)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        g.db = conn
    return g.db


@app.teardown_appcontext
def close_db(exception=None):
    """Close the per-request database connection at the end of the request."""
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    """Initialize the SQLite database and create required tables if missing."""
    conn = sqlite3.connect(DATABASE)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                item_type TEXT NOT NULL,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                location TEXT NOT NULL,
                date_reported TEXT NOT NULL,
                image_filename TEXT,
                verification_question TEXT,
                verification_answer TEXT,
                status TEXT NOT NULL DEFAULT 'open',
                claimed_by INTEGER REFERENCES users (id) ON DELETE SET NULL,
                category TEXT NOT NULL DEFAULT 'Other',
                is_urgent INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                message TEXT NOT NULL,
                is_read INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS item_matches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lost_item_id INTEGER NOT NULL,
                found_item_id INTEGER NOT NULL,
                score INTEGER NOT NULL,
                reason TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE (lost_item_id, found_item_id),
                FOREIGN KEY (lost_item_id) REFERENCES items (id) ON DELETE CASCADE,
                FOREIGN KEY (found_item_id) REFERENCES items (id) ON DELETE CASCADE
            );
            """
        )
        # Safely migrate existing items table if columns were added later.
        existing_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(items)").fetchall()
        }
        if "claimed_by" not in existing_cols:
            conn.execute(
                "ALTER TABLE items ADD COLUMN claimed_by INTEGER REFERENCES users (id) ON DELETE SET NULL"
            )
        if "category" not in existing_cols:
            conn.execute(
                "ALTER TABLE items ADD COLUMN category TEXT NOT NULL DEFAULT 'Other'"
            )
        if "is_urgent" not in existing_cols:
            conn.execute(
                "ALTER TABLE items ADD COLUMN is_urgent INTEGER NOT NULL DEFAULT 0"
            )
        conn.execute(
            "UPDATE items SET category = 'Bottles & Bags' WHERE title LIKE '%HydroFlask%' AND category = 'Other'"
        )
        conn.commit()
    finally:
        conn.close()


@app.before_request
def load_logged_in_user():
    """Load the currently logged-in user and unread notifications from session."""
    user_id = session.get("user_id")
    if user_id is None:
        g.user = None
        g.unread_notifications = []
    else:
        db = get_db()
        g.user = db.execute(
            "SELECT id, name, email FROM users WHERE id = ?", (user_id,)
        ).fetchone()
        if g.user is None:
            session.clear()
            g.unread_notifications = []
        else:
            g.unread_notifications = db.execute(
                """
                SELECT id, message, created_at
                FROM notifications
                WHERE user_id = ? AND is_read = 0
                ORDER BY id DESC
                """,
                (g.user["id"],),
            ).fetchall()


@app.context_processor
def inject_globals():
    """Make current_user, categories, and unread notifications available in templates."""
    unread = g.get("unread_notifications", [])
    return {
        "current_user": g.get("user"),
        "unread_notifications": unread,
        "unread_count": len(unread),
        "categories": ITEM_CATEGORIES,
    }


@app.errorhandler(413)
def request_too_large(error):
    flash("The uploaded photo is too large. The maximum size is 10 MB.", "error")
    return redirect(url_for("home"))


@app.template_filter("case_id")
def format_case_id(item_id):
    """Format an integer item id as a detective case number."""
    return f"#CASE-{int(item_id):03d}"


def login_required(view):
    """Redirect unauthenticated visitors to the login page."""
    @wraps(view)
    def wrapped_view(**kwargs):
        if g.user is None:
            flash("Please log in to access this page.", "error")
            return redirect(url_for("login"))
        return view(**kwargs)

    return wrapped_view


def _is_allowed_image(filename):
    """Return True if filename has an allowed image extension."""
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def _save_uploaded_image(file_storage):
    """Validate and save an uploaded image with a timestamp prefix.

    Returns (saved_filename, error_message).
    """
    if file_storage is None or not file_storage.filename:
        return None, None

    if not _is_allowed_image(file_storage.filename):
        return None, "Invalid image format. Allowed formats: PNG, JPG, JPEG, WEBP."

    safe_name = secure_filename(file_storage.filename)
    if not safe_name:
        return None, "Invalid image filename."

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
    unique_filename = f"{timestamp}_{safe_name}"
    os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
    destination = os.path.join(app.config["UPLOAD_FOLDER"], unique_filename)
    file_storage.save(destination)

    if Image is not None:
        try:
            with Image.open(destination) as img:
                img.verify()
        except (OSError, ValueError):
            if os.path.isfile(destination):
                os.remove(destination)
            return None, "The uploaded file is not a valid PNG, JPG, JPEG, or WEBP image."

    return unique_filename, None


def _load_pil_image(image_filename):
    """Safely load a copy of an uploaded image so file handles close immediately."""
    if not image_filename or Image is None:
        return None
    path = os.path.join(app.config["UPLOAD_FOLDER"], image_filename)
    if not os.path.isfile(path):
        return None
    try:
        with Image.open(path) as img:
            img.load()
            return img.convert("RGB")
    except OSError:
        return None


def _tokenize(text):
    """Extract normalized non-stopword tokens from text."""
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    return {w for w in words if w not in STOP_WORDS and len(w) > 1}


def _token_similarity(tokens_a, tokens_b):
    """Blend overlap coefficient and Jaccard similarity between two token sets."""
    if not tokens_a or not tokens_b:
        return 0.0
    intersection = len(tokens_a & tokens_b)
    if intersection == 0:
        return 0.0
    overlap = intersection / min(len(tokens_a), len(tokens_b))
    jaccard = intersection / len(tokens_a | tokens_b)
    return 0.65 * overlap + 0.35 * jaccard


def _compute_image_similarity(img_a, img_b):
    """Compute a 0..1 similarity score combining perceptual average hash and color histogram."""
    if img_a is None or img_b is None:
        return None

    # 8x8 grayscale average hash
    def _ahash(img):
        small = img.convert("L").resize((8, 8))
        pixels = list(small.getdata())
        avg = sum(pixels) / len(pixels)
        bits = 0
        for px in pixels:
            bits = (bits << 1) | (1 if px >= avg else 0)
        return bits

    hash_diff = (_ahash(img_a) ^ _ahash(img_b)).bit_count()
    hash_sim = 1.0 - (hash_diff / 64.0)

    # RGB histogram intersection (256 bins * 3 channels = 768 entries)
    hist_a = img_a.resize((64, 64)).histogram()
    hist_b = img_b.resize((64, 64)).histogram()
    total = float(sum(hist_a)) or 1.0
    hist_sim = sum(min(a, b) for a, b in zip(hist_a, hist_b)) / total

    return 0.5 * hash_sim + 0.5 * hist_sim


def _fallback_match_items(lost_item, found_item):
    """Score similarity between a lost item and found item without external APIs."""
    lost_title_tokens = _tokenize(lost_item["title"])
    found_title_tokens = _tokenize(found_item["title"])
    lost_all_tokens = lost_title_tokens | _tokenize(lost_item["description"])
    found_all_tokens = found_title_tokens | _tokenize(found_item["description"])

    title_seq = SequenceMatcher(
        None,
        (lost_item["title"] or "").lower(),
        (found_item["title"] or "").lower(),
    ).ratio()
    title_tok = _token_similarity(lost_title_tokens, found_title_tokens)
    title_score = 0.65 * title_tok + 0.35 * title_seq
    all_text_score = _token_similarity(lost_all_tokens, found_all_tokens)
    text_score = 0.55 * all_text_score + 0.45 * title_score

    lost_loc_tokens = _tokenize(lost_item["location"])
    found_loc_tokens = _tokenize(found_item["location"])
    loc_seq = SequenceMatcher(
        None,
        (lost_item["location"] or "").lower(),
        (found_item["location"] or "").lower(),
    ).ratio()
    loc_score = max(_token_similarity(lost_loc_tokens, found_loc_tokens), loc_seq * 0.85)

    img_a = _load_pil_image(lost_item["image_filename"])
    img_b = _load_pil_image(found_item["image_filename"])
    img_score = _compute_image_similarity(img_a, img_b)

    if img_score is not None:
        combined = 0.52 * text_score + 0.23 * loc_score + 0.25 * img_score
    else:
        combined = 0.72 * text_score + 0.28 * loc_score

    # Prevent minor location wording differences from suppressing a clear text match.
    if text_score >= 0.7:
        support = max(loc_score, img_score if img_score is not None else loc_score)
        combined = max(combined, 0.78 * text_score + 0.22 * support)

    lost_cat = (lost_item["category"] if "category" in lost_item.keys() else "Other") or "Other"
    found_cat = (found_item["category"] if "category" in found_item.keys() else "Other") or "Other"
    same_category = lost_cat == found_cat and lost_cat != "Other"
    if same_category and text_score >= 0.3:
        combined = min(1.0, combined + 0.06)

    score = max(0, min(100, int(round(combined * 100))))

    shared_keywords = sorted(lost_all_tokens & found_all_tokens)[:4]
    shared_locations = sorted(lost_loc_tokens & found_loc_tokens)[:2]

    reasons = []
    if shared_keywords:
        reasons.append(f"overlapping item keywords ({', '.join(shared_keywords)})")
    if shared_locations:
        reasons.append(f"matching campus location ({', '.join(shared_locations)})")
    if same_category:
        reasons.append(f"same category ({lost_cat})")
    if img_score is not None and img_score >= 0.6:
        reasons.append(f"visual image similarity ({int(round(img_score * 100))}%)")

    if reasons:
        reason = "Detected " + " and ".join(reasons) + "."
    elif score >= 40:
        reason = "Partial similarity in item title, description, or campus area."
    else:
        reason = "Limited overlap in item descriptions, locations, or photos."

    return score, reason


def _gemini_match_items(lost_item, found_item, api_key):
    """Use google-genai (gemini-2.5-flash) to compare a lost and found item."""
    if genai is None or genai_types is None:
        return None

    prompt = (
        "You are an AI Lost & Found Detective for a university campus.\n"
        "Compare the following Lost Item and Found Item and assess the likelihood "
        "that they are the exact same physical object.\n\n"
        f"LOST ITEM:\n"
        f"- Title: {lost_item['title']}\n"
        f"- Description: {lost_item['description']}\n"
        f"- Last Seen Location: {lost_item['location']}\n"
        f"- Date Lost: {lost_item['date_reported']}\n\n"
        f"FOUND ITEM:\n"
        f"- Title: {found_item['title']}\n"
        f"- Description: {found_item['description']}\n"
        f"- Found Location: {found_item['location']}\n"
        f"- Date Found: {found_item['date_reported']}\n\n"
        "Respond strictly with a JSON object containing:\n"
        '- "score": an integer from 0 to 100 representing match confidence\n'
        '- "reason": a concise 1-sentence explanation of why they match or do not match.'
    )

    contents = [prompt]
    lost_img = _load_pil_image(lost_item["image_filename"])
    found_img = _load_pil_image(found_item["image_filename"])
    if lost_img is not None:
        contents.extend(["Lost item photo:", lost_img])
    if found_img is not None:
        contents.extend(["Found item photo:", found_img])

    client = genai.Client(api_key=api_key)
    response = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=contents,
        config=genai_types.GenerateContentConfig(
            response_mime_type="application/json",
        ),
    )

    raw_text = (response.text or "").strip()
    if raw_text.startswith("```"):
        raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.DOTALL).strip()

    payload = json.loads(raw_text)
    score = max(0, min(100, int(round(float(payload["score"])))))
    reason = str(payload.get("reason") or "AI comparison completed.").strip()
    return score, reason


def compare_lost_and_found(lost_item, found_item):
    """Compare a lost and found item using Gemini when configured, or local similarity."""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if api_key:
        try:
            result = _gemini_match_items(lost_item, found_item, api_key)
            if result is not None:
                return result
        except Exception:
            # Fall back to local similarity so item posting never breaks if API fails.
            pass
    return _fallback_match_items(lost_item, found_item)


def _store_match_and_notify(db, lost_item, found_item, score, reason, notify=True):
    """Persist a match score and send notifications if the pair clears the threshold."""
    db.execute(
        """
        INSERT INTO item_matches (lost_item_id, found_item_id, score, reason)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(lost_item_id, found_item_id)
        DO UPDATE SET score = excluded.score, reason = excluded.reason
        """,
        (lost_item["id"], found_item["id"], score, reason),
    )

    if notify and score >= MATCH_THRESHOLD:
        lost_msg = (
            f"AI Match Alert ({score}%): Found item '{found_item['title']}' "
            f"may match your lost item '{lost_item['title']}'."
        )
        db.execute(
            "INSERT INTO notifications (user_id, message) VALUES (?, ?)",
            (lost_item["user_id"], lost_msg),
        )
        if found_item["user_id"] != lost_item["user_id"]:
            found_msg = (
                f"AI Match Alert ({score}%): Lost item '{lost_item['title']}' "
                f"may match the found item '{found_item['title']}' you reported."
            )
            db.execute(
                "INSERT INTO notifications (user_id, message) VALUES (?, ?)",
                (found_item["user_id"], found_msg),
            )


def _run_matching_for_new_item(db, new_item_id):
    """Compare a newly posted item against all open opposite-type items."""
    new_item = db.execute("SELECT * FROM items WHERE id = ?", (new_item_id,)).fetchone()
    if new_item is None:
        return 0

    opposite_type = "found" if new_item["item_type"] == "lost" else "lost"
    candidates = db.execute(
        "SELECT * FROM items WHERE item_type = ? AND status = 'open'",
        (opposite_type,),
    ).fetchall()

    high_matches = 0
    for candidate in candidates:
        if new_item["item_type"] == "lost":
            lost_item, found_item = new_item, candidate
        else:
            lost_item, found_item = candidate, new_item

        score, reason = compare_lost_and_found(lost_item, found_item)
        _store_match_and_notify(db, lost_item, found_item, score, reason, notify=True)
        if score >= MATCH_THRESHOLD:
            high_matches += 1

    db.commit()
    return high_matches


def _extract_match_clues(lost_item, found_item, reason):
    """Build structured clue pills for a lost/found candidate pair."""
    clues = []
    lost_cat = (lost_item["category"] if "category" in lost_item.keys() else "Other") or "Other"
    found_cat = (found_item["category"] if "category" in found_item.keys() else "Other") or "Other"
    if lost_cat == found_cat and lost_cat != "Other":
        clues.append("Category Match")

    reason_lower = (reason or "").lower()
    lost_loc = _tokenize(lost_item["location"])
    found_loc = _tokenize(found_item["location"])
    if (lost_loc & found_loc) or "location" in reason_lower:
        clues.append("Location Match")

    lost_kw = _tokenize(lost_item["title"]) | _tokenize(lost_item["description"])
    found_kw = _tokenize(found_item["title"]) | _tokenize(found_item["description"])
    if (lost_kw & found_kw) or "keyword" in reason_lower:
        clues.append("Keyword Overlap")

    img_a = _load_pil_image(lost_item["image_filename"])
    img_b = _load_pil_image(found_item["image_filename"])
    img_sim = _compute_image_similarity(img_a, img_b)
    if (img_sim is not None and img_sim >= 0.55) or any(
        word in reason_lower for word in ("visual", "photo", "image")
    ):
        clues.append("Visual Match")

    if not clues:
        clues.append("General Similarity")
    return clues


def _get_top_matches_for_item(db, item, limit=5):
    """Return top opposite-type match candidates for the item detail view."""
    opposite_type = "found" if item["item_type"] == "lost" else "lost"
    candidates = db.execute(
        "SELECT * FROM items WHERE item_type = ? ORDER BY id DESC",
        (opposite_type,),
    ).fetchall()

    results = []
    dirty = False
    for candidate in candidates:
        if item["item_type"] == "lost":
            lost_item, found_item = item, candidate
        else:
            lost_item, found_item = candidate, item

        cached = db.execute(
            "SELECT score, reason FROM item_matches WHERE lost_item_id = ? AND found_item_id = ?",
            (lost_item["id"], found_item["id"]),
        ).fetchone()

        if cached is not None:
            score, reason = cached["score"], cached["reason"]
        elif candidate["status"] == "open":
            score, reason = compare_lost_and_found(lost_item, found_item)
            _store_match_and_notify(db, lost_item, found_item, score, reason, notify=False)
            dirty = True
        else:
            continue

        results.append(
            {
                "candidate": candidate,
                "score": score,
                "reason": reason,
                "clues": _extract_match_clues(lost_item, found_item, reason),
            }
        )

    if dirty:
        db.commit()

    results.sort(key=lambda entry: (entry["score"], entry["candidate"]["id"]), reverse=True)
    return results[:limit]


def _handle_item_report(item_type, template_name):
    """Handle GET/POST for reporting either a lost or found item."""
    if request.method == "POST":
        title = request.form.get("title", "").strip()
        description = request.form.get("description", "").strip()
        location = request.form.get("location", "").strip()
        date_reported = request.form.get("date_reported", "").strip()
        category = request.form.get("category", "Other").strip()
        if category not in ITEM_CATEGORIES:
            category = "Other"
        is_urgent = 1 if request.form.get("is_urgent") else 0
        verification_question = request.form.get("verification_question", "").strip() or None
        verification_answer = request.form.get("verification_answer", "").strip() or None

        error = None
        if not title:
            error = "Item title is required."
        elif len(title) > 120:
            error = "Item title must be 120 characters or fewer."
        elif not description:
            error = "Category or description is required."
        elif len(description) > 2000:
            error = "Description must be 2,000 characters or fewer."
        elif not location:
            error = "Location is required."
        elif len(location) > 200:
            error = "Location must be 200 characters or fewer."
        elif not date_reported:
            error = "Date is required."
        elif item_type == "found" and (not verification_question or not verification_answer):
            error = "Verification question and expected secret answer are required for found items."
        elif item_type == "found" and len(verification_question) > 300:
            error = "Verification question must be 300 characters or fewer."
        elif item_type == "found" and len(verification_answer) > 300:
            error = "Verification answer must be 300 characters or fewer."

        image_filename = None
        if error is None:
            image_filename, upload_error = _save_uploaded_image(request.files.get("photo"))
            if upload_error is not None:
                error = upload_error

        if error is None:
            db = get_db()
            cursor = db.execute(
                """
                INSERT INTO items (
                    user_id, item_type, title, description, location,
                    date_reported, image_filename, verification_question,
                    verification_answer, status, category, is_urgent
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    g.user["id"],
                    item_type,
                    title,
                    description,
                    location,
                    date_reported,
                    image_filename,
                    verification_question if item_type == "found" else None,
                    verification_answer if item_type == "found" else None,
                    "open",
                    category,
                    is_urgent,
                ),
            )
            db.commit()
            new_item_id = cursor.lastrowid
            high_matches = _run_matching_for_new_item(db, new_item_id)

            label = "lost" if item_type == "lost" else "found"
            if high_matches > 0:
                flash(
                    f"Your {label} item report has been posted! AI Detective found {high_matches} potential match(es) — check your notifications.",
                    "success",
                )
            else:
                flash(f"Your {label} item report has been posted!", "success")
            return redirect(url_for("item_detail", item_id=new_item_id))

        flash(error, "error")

    return render_template(template_name)


@app.route("/")
def home():
    """Render the campus portal home page with lost and found feeds and impact stats."""
    db = get_db()
    query = """
        SELECT items.id, items.item_type, items.title, items.description,
               items.location, items.date_reported, items.image_filename,
               items.status, items.category, items.is_urgent,
               users.name AS reporter_name
        FROM items
        JOIN users ON items.user_id = users.id
        WHERE items.item_type = ?
        ORDER BY items.is_urgent DESC, items.id DESC
    """
    lost_items = db.execute(query, ("lost",)).fetchall()
    found_items = db.execute(query, ("found",)).fetchall()

    stats = {
        "total_cases": db.execute("SELECT COUNT(*) FROM items").fetchone()[0],
        "ai_matches": db.execute(
            "SELECT COUNT(*) FROM item_matches WHERE score >= ?", (MATCH_THRESHOLD,)
        ).fetchone()[0],
        "items_reunited": db.execute(
            "SELECT COUNT(*) FROM items WHERE status = 'Claimed / Verified'"
        ).fetchone()[0],
    }
    top_detectives = db.execute(
        """
        SELECT users.name, COUNT(items.id) AS verified_returns
        FROM items
        JOIN users ON items.user_id = users.id
        WHERE items.item_type = 'found' AND items.status = 'Claimed / Verified'
        GROUP BY users.id
        ORDER BY verified_returns DESC, users.name ASC
        LIMIT 5
        """
    ).fetchall()

    return render_template(
        "index.html",
        lost_items=lost_items,
        found_items=found_items,
        stats=stats,
        top_detectives=top_detectives,
    )


@app.route("/item/<int:item_id>", methods=["GET", "POST"])
def item_detail(item_id):
    """Display an item's details, top AI matches, and ownership verification flow."""
    db = get_db()
    item = db.execute(
        """
        SELECT items.*, users.name AS reporter_name, users.email AS reporter_email
        FROM items
        JOIN users ON items.user_id = users.id
        WHERE items.id = ?
        """,
        (item_id,),
    ).fetchone()

    if item is None:
        abort(404)

    if request.method == "POST":
        if g.user is None:
            flash("Please log in to verify ownership and claim this item.", "error")
            return redirect(url_for("login"))

        if item["item_type"] != "found":
            flash("Ownership verification is only available for found items.", "error")
            return redirect(url_for("item_detail", item_id=item_id))

        if g.user["id"] == item["user_id"]:
            flash("The finder cannot claim an item they reported.", "error")
            return redirect(url_for("item_detail", item_id=item_id))

        if item["status"] != "open":
            flash("This item has already been claimed and verified.", "error")
            return redirect(url_for("item_detail", item_id=item_id))

        submitted_answer = request.form.get("verification_answer", "").strip().lower()
        expected_answer = (item["verification_answer"] or "").strip().lower()

        if not submitted_answer:
            flash("Please enter an answer to the verification question.", "error")
        elif submitted_answer == expected_answer:
            db.execute(
                "UPDATE items SET status = ?, claimed_by = ? WHERE id = ?",
                ("Claimed / Verified", g.user["id"], item_id),
            )
            claim_msg = (
                f"Item Claimed: {g.user['name']} ({g.user['email']}) verified ownership "
                f"of your found item '{item['title']}'!"
            )
            db.execute(
                "INSERT INTO notifications (user_id, message) VALUES (?, ?)",
                (item["user_id"], claim_msg),
            )
            db.commit()
            flash(
                "Ownership verified! The finder's contact details are now unlocked below so you can arrange pickup.",
                "success",
            )
            return redirect(url_for("item_detail", item_id=item_id))
        else:
            flash(
                "Incorrect verification answer. Please double-check the secret detail and try again.",
                "error",
            )

    top_matches = _get_top_matches_for_item(db, item)
    can_view_contact = (
        item["status"] == "Claimed / Verified"
        and g.user is not None
        and (g.user["id"] == item["claimed_by"] or g.user["id"] == item["user_id"])
    )
    return render_template(
        "item_detail.html",
        item=item,
        top_matches=top_matches,
        can_view_contact=can_view_contact,
    )


@app.route("/notifications/<int:notification_id>/read", methods=["POST"])
@login_required
def mark_notification_read(notification_id):
    """Mark a single notification as read for the logged-in user."""
    db = get_db()
    db.execute(
        "UPDATE notifications SET is_read = 1 WHERE id = ? AND user_id = ?",
        (notification_id, g.user["id"]),
    )
    db.commit()
    return redirect(url_for("home"))


@app.route("/report-lost", methods=["GET", "POST"])
@login_required
def report_lost():
    """Report a lost item."""
    return _handle_item_report("lost", "report_lost.html")


@app.route("/report-found", methods=["GET", "POST"])
@login_required
def report_found():
    """Report a found item with an ownership verification question."""
    return _handle_item_report("found", "report_found.html")


@app.route("/register", methods=["GET", "POST"])
def register():
    """Handle student registration."""
    if g.user is not None:
        return redirect(url_for("home"))

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        error = None
        if not name:
            error = "Full name is required."
        elif len(name) > 120:
            error = "Full name must be 120 characters or fewer."
        elif not email:
            error = "Email address is required."
        elif len(email) > 254:
            error = "Email address must be 254 characters or fewer."
        elif not password or len(password) < 6:
            error = "Password must be at least 6 characters long."

        if error is None:
            db = get_db()
            try:
                db.execute(
                    "INSERT INTO users (name, email, password_hash) VALUES (?, ?, ?)",
                    (name, email, generate_password_hash(password)),
                )
                db.commit()
            except sqlite3.IntegrityError:
                error = "An account with that email is already registered."
            else:
                flash("Registration successful! Please log in.", "success")
                return redirect(url_for("login"))

        flash(error, "error")

    return render_template("register.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    """Handle student login."""
    if g.user is not None:
        return redirect(url_for("home"))

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        error = None
        user = get_db().execute(
            "SELECT id, name, email, password_hash FROM users WHERE email = ?",
            (email,),
        ).fetchone()

        if user is None or not check_password_hash(user["password_hash"], password):
            error = "Invalid email or password."

        if error is None:
            session.clear()
            session["user_id"] = user["id"]
            flash(f"Welcome back, {user['name']}!", "success")
            return redirect(url_for("home"))

        flash(error, "error")

    return render_template("login.html")


@app.route("/logout", methods=["GET", "POST"])
def logout():
    """Log out the current user and clear the session."""
    session.clear()
    flash("You have been logged out.", "success")
    return redirect(url_for("home"))


def seed_sample_data():
    """Seed 2 matching sample campus items on startup if items table is empty."""
    conn = sqlite3.connect(DATABASE)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        item_count = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        if item_count > 0:
            return

        demo_users = [
            ("Maya Lin", "maya.lin@campus.edu", "demo1234"),
            ("Alex Rivera", "alex.rivera@campus.edu", "demo1234"),
        ]
        for name, email, raw_pw in demo_users:
            conn.execute(
                "INSERT OR IGNORE INTO users (name, email, password_hash) VALUES (?, ?, ?)",
                (name, email, generate_password_hash(raw_pw)),
            )

        owner = conn.execute(
            "SELECT id FROM users WHERE email = ?", ("maya.lin@campus.edu",)
        ).fetchone()
        finder = conn.execute(
            "SELECT id FROM users WHERE email = ?", ("alex.rivera@campus.edu",)
        ).fetchone()

        conn.execute(
            """
            INSERT INTO items (
                user_id, item_type, title, description, location,
                date_reported, image_filename, verification_question,
                verification_answer, status, category, is_urgent
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                owner["id"],
                "lost",
                "Blue HydroFlask Water Bottle",
                "32oz matte blue insulated HydroFlask water bottle with a campus outdoor club sticker.",
                "Main Library 2nd Floor",
                "2026-12-09",
                None,
                None,
                None,
                "open",
                "Bottles & Bags",
                1,
            ),
        )
        found_cursor = conn.execute(
            """
            INSERT INTO items (
                user_id, item_type, title, description, location,
                date_reported, image_filename, verification_question,
                verification_answer, status, category, is_urgent
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                finder["id"],
                "found",
                "Blue HydroFlask Bottle",
                "Found a blue insulated HydroFlask water bottle near the Main Library quiet study desks.",
                "Main Library 2nd Floor Quiet Zone",
                "2026-12-10",
                None,
                "What sticker is on the side of the bottle?",
                "Campus outdoor club",
                "open",
                "Bottles & Bags",
                0,
            ),
        )
        conn.commit()
        _run_matching_for_new_item(conn, found_cursor.lastrowid)
    finally:
        conn.close()


init_db()
seed_sample_data()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))
