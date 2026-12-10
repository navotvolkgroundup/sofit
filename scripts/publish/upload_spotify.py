#!/usr/bin/env python3
"""Schedule a full video episode on Spotify for Creators (the show's host).

Same contract as the other uploaders, over the same ws-scraper Chrome profile:
`--dry` uploads the file, fills the wizard and screenshots WITHOUT publishing;
only `--submit` clicks Schedule. A scheduled episode never gets a Publish
click; a review step that would publish now is a refusal there. Publish is
clicked only for a plan with "publish_mode": "now" AND --submit, after the
file finished uploading and the Now radio read back checked.

    upload_spotify.py --login                      # one-time headed Spotify login
    upload_spotify.py --clip episode --plan plan.json --dry
    upload_spotify.py --clip episode --plan plan.json --submit

Plan keys on the post: "spotify_title", "spotify_description" (hashtags go in
the description - Spotify has no per-episode tags field), "date"; plan
"time_local" and "episode" (WS214 -> episode number 214). The video is
{clips_dir}/{episode}_episode.mp4, the same file YouTube gets.

`date` + `time_local` are an Asia/Jerusalem wall clock. They are written into
the inputs as that clock, not converted to UTC (a late-evening slot would
otherwise land on the next day).

--submit is refused unless seo.check passes, the title is not already on the
Episodes list, and the title, description, date and time all read back.
"scheduled for" on the wizard's own schedule step is not a success; the
Episodes list (or an open.spotify.com episode link) has to show the date.

The wizard (probed 2026-12-10): Upload -> Details (title, description in a Slate
rich-text editor, episode number, thumbnails) -> Review ("Review and publish",
with the Now / Schedule radios at the top and Publish in the footer, greyed
until the upload shows "Preview ready!"). Every fill is read back before it
counts (see `_fill_description`), anything that hangs fails loudly with a
screenshot, an interrupted draft is resumed instead of duplicated, and a failed
run saves the draft with its title through the wizard's "Save draft?" dialog.
Plan "thumbnail": "none" (or a path that doesn't exist) keeps Spotify's own
thumbnails: no custom cover.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import seo

PROFILE = Path.home() / ".ws-scraper" / "profile"
DASH = "https://creators.spotify.com/pod/dashboard/episodes"
WIZARD = "https://creators.spotify.com/pod/dashboard/episode/wizard"
JERUSALEM = ZoneInfo("Asia/Jerusalem")

# The commit loop may click these and nothing else. "Publish" goes live now
# when the schedule did not stick, so it is not in the list.
SPOTIFY_COMMIT_LABELS = ("Next", "Schedule")

# Upload waits. A 5 GB episode takes about 25 minutes on the box's uplink, so
# the whole wait is capped at 30; the percentage also has to keep moving.
UPLOAD_TIMEOUT_S = 30 * 60
STALL_TIMEOUT_S = 10 * 60

_BIDI = re.compile(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_LOGIN_URL = ("accounts.spotify.com", "/login", "login.spotify.com")
_LOGIN_BODY = re.compile(
    r"(?i)(log in to spotify|log in with spotify|continue with google|"
    r"email or username|sign up to spotify|התחברות|התחבר ל)")
# The Episodes dashboard is logged-in-only. A login page on
# creators.spotify.com does not show it. Hebrew UI says פרקים.
_EPISODES = re.compile(r"(?i)\bepisodes\b|פרקים")
# A sentence about what WILL happen, not the "Publish now" radio's label.
# That label stays in the DOM when Schedule is the selected option.
_WILL_PUBLISH_NOW = re.compile(
    r"(?i)("
    r"will be published immediately|"
    r"published immediately|"
    r"publish immediately|"
    r"available immediately|"
    r"will go live now|"
    r"going live now|"
    r"available to (?:listeners|everyone) now|"
    r"יפורסם מיד|זמין מיד"
    r")"
)
_MONTHS = ("January", "February", "March", "April", "May", "June",
           "July", "August", "September", "October", "November", "December")
_ABBR = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
         "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _cfg() -> dict:
    p = Path.home() / ".sofit" / "publish.json"
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


CLIPS_DIR = Path(_cfg().get("clips_dir", "~/Downloads")).expanduser()


def episode_number(episode: str) -> str:
    """'WS214' -> '214'; '' when the plan's episode has no number."""
    m = re.search(r"(\d+)$", episode or "")
    return m.group(1) if m else ""


def jerusalem_when(date_iso: str, time_local: str) -> datetime:
    """Asia/Jerusalem wall clock for a plan date and `time_local`.

    The clock is not converted. 23:30 stays 23:30, including on a day when
    Jerusalem is UTC+2 and a UTC conversion would still be the same calendar
    day only by luck.
    """
    naive = datetime.strptime(f"{date_iso} {time_local}", "%Y-%m-%d %H:%M")
    return naive.replace(tzinfo=JERUSALEM)


def input_fill_value(input_type: str, when: datetime, kind: str) -> str:
    """Value for Playwright's fill().

    `input[type=date]` throws on `%m/%d/%Y`. `input[type=time]` throws on
    `%I:%M %p`. Both want the ISO / 24-hour form. `datetime-local` wants
    `YYYY-MM-DDTHH:MM`. A text input gets the same unambiguous form so the
    readback can compare it; this function never emits a US locale string.
    """
    if kind not in ("date", "time"):
        raise ValueError(kind)
    kind_of = (input_type or "").lower()
    wall_d = when.strftime("%Y-%m-%d")
    wall_t = when.strftime("%H:%M")
    if kind_of == "datetime-local":
        return f"{wall_d}T{wall_t}"
    if kind == "date":
        return wall_d
    return wall_t


def _same_clock(got: str, when: datetime) -> bool:
    g = " ".join((got or "").replace("\u202f", " ").replace("\u00a0", " ").split())
    hhmm = when.strftime("%H:%M")
    # type=time may read back with seconds (HH:MM:SS).
    if g == hhmm or g.startswith(hhmm + ":"):
        return True
    upper = g.upper()
    compact = upper.replace(" ", "")
    for raw, fmt in ((upper, "%I:%M %p"), (compact, "%I:%M%p")):
        try:
            parsed = datetime.strptime(raw, fmt)
        except ValueError:
            continue
        return parsed.hour == when.hour and parsed.minute == when.minute
    return False


def schedule_inputs_match(got_date: str, got_time: str, when: datetime) -> bool:
    """The date/time inputs actually hold the planned Jerusalem clock.

    `fill()` returning is not this. A type=date input reads back as
    YYYY-MM-DD; a datetime-local input reads back as YYYY-MM-DDTHH:MM.
    """
    gd = (got_date or "").strip()
    gt = (got_time or "").strip()
    iso_d = when.strftime("%Y-%m-%d")
    iso_t = when.strftime("%H:%M")
    if "T" in gd:
        date_part, _, time_part = gd.partition("T")
        return date_part == iso_d and time_part[:5] == iso_t
    if gd != iso_d:
        return False
    return _same_clock(gt, when)


def date_phrases(when: datetime) -> tuple[str, ...]:
    """Spellings a review step might use for this calendar day."""
    d, m, y = when.day, when.month, when.year
    mon, ab = _MONTHS[m - 1], _ABBR[m - 1]
    return (
        f"{y:04d}-{m:02d}-{d:02d}",
        f"{mon} {d}, {y}",
        f"{ab} {d}, {y}",
        f"{d} {mon} {y}",
        f"{d} {ab} {y}",
        f"{m}/{d}/{y}",
        f"{m:02d}/{d:02d}/{y}",
        f"{d}/{m}/{y}",
        f"{d:02d}/{m:02d}/{y}",
        f"{d}.{m}.{y}",
        f"{d:02d}.{m:02d}.{y}",
    )


def clock_forms(when: datetime) -> tuple[str, ...]:
    h12 = when.hour % 12 or 12
    suffix = "AM" if when.hour < 12 else "PM"
    hhmm = f"{when.hour:02d}:{when.minute:02d}"
    h12s = f"{h12}:{when.minute:02d}"
    return (hhmm, f"{h12s} {suffix}", f"{h12s}{suffix}", f"{h12s} {suffix.lower()}")


def _squash(text: str) -> str:
    return " ".join((text or "").replace("\u202f", " ").replace("\u00a0", " ").split())


def date_visible(text: str, when: datetime) -> bool:
    """Some spelling of this calendar day appears in `text`."""
    flat = _squash(text)
    return any(phrase in flat for phrase in date_phrases(when))


def review_shows_when(text: str, when: datetime) -> bool:
    """The review step shows this date and this clock time."""
    flat = _squash(text)
    if not date_visible(flat, when):
        return False
    return any(form in flat for form in clock_forms(when))


def zone_is_jerusalem(label: str | None) -> bool | None:
    """True/False for a visible timezone control, None when there isn't one.

    None does not mean the zone is Jerusalem. It means the wizard didn't
    expose a control, so the account timezone is whatever the host set and
    the dry-run screenshot is the check. A control that names some other
    zone is a hard failure.
    """
    if label is None or not str(label).strip():
        return None
    return "jerusalem" in str(label).lower()


def publish_now_selected(control_state: str, review_text: str) -> bool:
    """True when the episode would go live now.

    The bare label "Publish now" is not enough: that radio stays on the
    schedule step while Schedule is selected. A selected "now" control, or
    a sentence that says the episode will be available immediately, is.
    """
    state = (control_state or "").strip().lower()
    if state == "now":
        return True
    if state == "schedule":
        return False
    return bool(_WILL_PUBLISH_NOW.search(review_text or ""))


def _flat(text: str) -> str:
    return " ".join(_BIDI.sub("", text or "").split())


def titles_match(planned: str, got: str) -> bool:
    return _flat(planned) == _flat(got)


def description_readback_ok(planned: str, got: str) -> bool:
    """Each planned chapter line is its own line in the editor.

    Comparing the first 30 characters and the hashtag set missed a rich
    editor that joined every chapter onto one line. Prose lines have to be
    present too, so a chapters-only readback does not pass.
    """
    if seo.hashtags(got) != seo.hashtags(planned):
        return False
    if seo.chapter_lines(planned) != seo.chapter_lines(got):
        return False
    flat_got = _flat(got)
    for raw in (planned or "").splitlines():
        line = _flat(raw)
        if not line or line.startswith("#"):
            continue
        if seo.chapter_lines(raw):
            continue
        if line not in flat_got:
            return False
    return True


def description_flat_ok(planned: str, got: str) -> bool:
    """Looser readback for the Review card, which flattens newlines.

    Spotify's Review card shows the description as one run of text, so
    `chapter_lines(got)` can be empty even when every chapter is there.
    Accept when each planned chapter and each prose line is a substring of
    the flattened text and the card shows no hashtag that disagrees. Use it
    for the Review card only; the editor itself is read with the strict
    `description_readback_ok`.
    """
    flat_got = _flat(got)
    if not flat_got:
        return False
    if seo.hashtags(got) and seo.hashtags(got) != seo.hashtags(planned):
        return False
    for ch in seo.chapter_lines(planned):
        if _flat(ch) not in flat_got:
            return False
    for raw in (planned or "").splitlines():
        line = _flat(raw)
        if not line or line.startswith("#") or seo.chapter_lines(raw):
            continue
        if line not in flat_got:
            return False
    return True


# --- description editor / upload progress: pure readers -------------------

DESC_LIMIT = 4000
_COUNTER = re.compile(r"(\d[\d,]*)\s*/\s*4000")
_UPLOAD_PCT = re.compile(r"(?i)(?:uploading|מעלה)\s*\(\s*(\d{1,3})\s*%\s*\)")
_UPLOAD_READY = re.compile(
    r"(?i)(preview ready|upload complete|upload finished|"
    r"התצוגה המקדימה מוכנה|ההעלאה הושלמה)")
_PLACEHOLDER = "what else do you want"


def parse_char_count(body: str) -> int | None:
    """The editor's own "N / 4000" counter from the page text, or None."""
    m = _COUNTER.search(body or "")
    if not m:
        return None
    return int(m.group(1).replace(",", ""))


def parse_upload_state(body: str) -> tuple[str, int | None]:
    """("uploading", pct) / ("ready", 100) / ("unknown", None) from footer text."""
    text = body or ""
    m = _UPLOAD_PCT.search(text)
    if m:
        return "uploading", min(100, int(m.group(1)))
    if _UPLOAD_READY.search(text):
        return "ready", 100
    return "unknown", None


def description_count_ok(planned: str, count: int | None) -> bool:
    """The editor's counter agrees with the planned text length.

    A fill() that silently no-ops leaves the counter at 0 while the page
    looks normal. A counter that is missing cannot disprove the text, so it
    does not block (the text readback still has to pass).
    """
    if count is None:
        return True
    want = len(planned or "")
    if want == 0:
        return count == 0
    return abs(count - want) <= max(8, int(want * 0.03))


def editor_is_empty(text: str, count: int | None) -> bool:
    flat = _BIDI.sub("", (text or "").replace("\ufeff", "")).strip()
    if flat.lower().startswith(_PLACEHOLDER):
        return True
    if count is not None:
        return count == 0
    return not flat


def media_seconds(length: str) -> int | None:
    """'00:06' / '53:20' / '01:14:04' -> seconds; None when it isn't a length."""
    parts = (length or "").strip().split(":")
    if not 2 <= len(parts) <= 3 or not all(p.isdigit() for p in parts):
        return None
    secs = 0
    for p in parts:
        secs = secs * 60 + int(p)
    return secs


_ROW_STATUS = (
    ("draft", re.compile(r"(?i)\bdraft\b|טיוטה")),
    ("scheduled", re.compile(r"(?i)\bscheduled\b|מתוזמן")),
    ("published", re.compile(r"(?i)\bpublished\b|פורסם")),
)
_ROW_LENGTH = re.compile(r"(?<![\d:/])(\d{1,2}:\d{2}(?::\d{2})?)(?![\d:/])")


def parse_episode_row(row: dict) -> dict:
    """{'href','title','text'} from the Episodes list -> title/status/length_s/href."""
    text = row.get("text") or ""
    if row.get("title"):
        text = text.replace(row["title"], " ", 1)  # a title can say "draft"
    status = ""
    for name, rx in _ROW_STATUS:
        if rx.search(text):
            status = name
            break
    m = _ROW_LENGTH.search(text)
    return {"href": row.get("href") or "", "title": _flat(row.get("title") or ""),
            "status": status, "length_s": media_seconds(m.group(1)) if m else None}


def classify_listing(rows: list[dict], title: str, media_s: int | None,
                     tolerance_s: int = 3) -> dict:
    """What the Episodes list says about this upload.

    `taken`: a row that is not a draft already carries the title. Never
    create a second one. `resume`: href of a Draft to continue instead of
    creating a duplicate, either with exactly this title or an "Untitled"
    draft whose length matches the media (what an interrupted run leaves
    behind). The newest row wins (the list is newest first).
    """
    want = _flat(title)
    out = {"taken": False, "resume": None, "why": ""}
    parsed = [parse_episode_row(r) for r in rows or []]
    for r in parsed:
        if r["title"] == want and r["status"] != "draft":
            out["taken"] = True
            out["why"] = f"episode already {r['status'] or 'listed'}"
            return out
    for r in parsed:
        if r["status"] == "draft" and r["title"] == want and r["href"]:
            out["resume"] = r["href"]
            out["why"] = "draft with this title"
            return out
    if media_s:
        for r in parsed:
            if (r["status"] == "draft" and r["href"]
                    and r["title"].lower() in ("untitled", "ללא כותרת")
                    and r["length_s"] is not None
                    and abs(r["length_s"] - media_s) <= tolerance_s):
                out["resume"] = r["href"]
                out["why"] = f"untitled draft, length {r['length_s']}s matches media"
                return out
    return out


def published_row_ok(rows: list[dict], title: str) -> bool:
    """The Episodes list shows this title and it is no longer a draft."""
    want = _flat(title)
    for r in (parse_episode_row(x) for x in rows or []):
        if r["title"] == want and r["status"] in ("published", "scheduled"):
            return True
    return False


_NOW_LABELS = re.compile(r"(?i)^(now|publish now|immediately|עכשיו|מיד|פרסם עכשיו)$")
_SCHEDULE_LABELS = re.compile(r"(?i)^(schedule|תזמון|תזמן)$")


def label_is_now(text: str) -> bool:
    return bool(_NOW_LABELS.match(_flat(text)))


def label_is_schedule(text: str) -> bool:
    return bool(_SCHEDULE_LABELS.match(_flat(text)))


def episode_title_listed(list_text: str, title: str) -> bool:
    """The Episodes dashboard text already contains this full title."""
    want = _flat(title)
    if not want:
        return False
    return want in _flat(list_text)


def list_text_minus_query(list_text: str, query: str) -> str:
    """Drop one copy of `query` so a search box holding the title is not a row."""
    flat = _flat(list_text)
    q = _flat(query)
    if not q:
        return flat
    return flat.replace(q, " ", 1)


_WIZARD_URL = re.compile(r"/episode/(?:[A-Za-z0-9]+/)?wizard")


def in_wizard(url: str) -> bool:
    """On the episode wizard, with or without a draft id in the path.

    A fresh wizard is .../episode/wizard; once Spotify gives the draft an id
    it is .../episode/<id>/wizard. A plain substring test for "episode/wizard"
    misses the second form, so a loop meant to stop on leaving the wizard
    would never see that it was still in it."""
    return bool(_WIZARD_URL.search(url or ""))


def spotify_url_is_login(url: str) -> bool:
    u = (url or "").lower()
    return any(bit in u for bit in _LOGIN_URL)


def spotify_body_is_login(body: str) -> bool:
    return bool(_LOGIN_BODY.search(body or ""))


def spotify_episodes_visible(body: str) -> bool:
    """The Episodes list, not a login page that happens to mention the show."""
    if spotify_body_is_login(body):
        return False
    return bool(_EPISODES.search(body or ""))


def spotify_session_ready(url: str, body: str) -> bool:
    """Logged in only when the Episodes surface is actually showing.

    `creators.spotify.com` without the word "login" is not enough: the
    redirect after a login page can pause on that host, and some login
    screens are served from creators.spotify.com itself.
    """
    if spotify_url_is_login(url):
        return False
    return spotify_episodes_visible(body)


def spotify_wizard_logged_out(url: str, body: str) -> bool:
    """A login wall, including one whose URL is still creators.spotify.com."""
    if spotify_url_is_login(url):
        return True
    return spotify_body_is_login(body)


def date_near_title(text: str, title: str, when: datetime, window: int = 800) -> bool:
    """The planned date sits next to this title, not elsewhere on the page.

    A dashboard can show today's date in the chrome and this title on a row
    that was scheduled for a different day. The date has to fall within
    `window` characters of the title.
    """
    flat = _flat(text)
    want = _flat(title)
    idx = flat.find(want)
    if idx < 0:
        return False
    start = max(0, idx - window)
    end = idx + len(want) + window
    return date_visible(flat[start:end], when)


def spotify_committed(url: str, body: str, title: str, when: datetime,
                      episode_link: str | None) -> bool:
    """Post-commit confirmation.

    The wizard schedule step contains "scheduled for" before anything is
    committed. That sentence is not a success, and neither is an
    open.spotify.com link still sitting inside the wizard (the link can
    exist before the episode is scheduled). Success is a page that has left
    the wizard: the Episodes list showing this title with the planned date
    beside it, or that same pair next to an open.spotify.com episode link.
    """
    if in_wizard(url):
        return False
    if not date_near_title(body, title, when):
        return False
    on_list = "/episodes" in (url or "")
    link_ok = "open.spotify.com/episode/" in (episode_link or "")
    return on_list or link_ok


def spotify_outcome(*, dry: bool, seo_problems: list[str], readback_failed: list[str],
                    duplicate: bool, publish_now: bool,
                    allow_publish_now: bool = False) -> tuple[str, int]:
    """Status and exit code before a Schedule/Publish click, or after a bad readback.

    `ready_to_commit` is the only submit result that may click Schedule/Publish.
    Publish-now is refused unless the plan sets publish_mode=now
    (`allow_publish_now`). Dry then reports dry_ok so Navot can approve.
    """
    if publish_now and not allow_publish_now:
        return "publish_now_refused", 6
    if duplicate:
        return "duplicate_refused", 6
    if seo_problems:
        return ("dry_refused" if dry else "seo_refused"), 7
    if readback_failed:
        return ("dry_readback_failed" if dry else "readback_refused"), 6
    if dry:
        return "dry_ok", 0
    return "ready_to_commit", 0


def _emit(payload: dict, code: int) -> int:
    print(json.dumps(payload, ensure_ascii=False))
    return code


def _body(page) -> str:
    try:
        return page.inner_text("body")
    except Exception:  # noqa: BLE001 - navigation can detach the document
        return ""


def _click_schedule_control(page) -> bool:
    """Click a visible Schedule control, not the first text node named that.

    `get_by_text('^Schedule$').first` can hit a heading or a nav label and
    report success. Only a button, radio, or label counts, and the date
    input has to be readable afterwards or the readback fails.
    """
    return bool(page.evaluate(
        """() => {
          const vis = e => !!(e.offsetWidth || e.offsetHeight);
          const nodes = [...document.querySelectorAll(
            'button, [role="radio"], [role="button"], label')];
          const hit = nodes.find(el => vis(el) &&
            (el.innerText || el.getAttribute('aria-label') || '').trim() === 'Schedule');
          if (!hit) return false;
          hit.click();
          return true;
        }"""))


def _input_type(locator) -> str:
    try:
        return locator.evaluate(
            "el => (el.getAttribute('type') || 'text').toLowerCase()") or "text"
    except Exception:  # noqa: BLE001
        return "text"


def _selected_publish_mode(page) -> str:
    try:
        return page.evaluate(
            """() => {
              const nodes = [...document.querySelectorAll(
                '[role=radio], input[type=radio], [role=switch], button')];
              for (const el of nodes) {
                const on = el.getAttribute('aria-checked') === 'true' || el.checked
                  || el.getAttribute('aria-pressed') === 'true';
                if (!on) continue;
                const t = (el.innerText || el.getAttribute('aria-label') || el.value || '')
                  .trim().toLowerCase();
                if (t === 'now' || t === 'publish now' || t === 'immediately') return 'now';
                if (t === 'schedule' || t.startsWith('schedule ')) return 'schedule';
              }
              return '';
            }""") or ""
    except Exception:  # noqa: BLE001
        return ""


def _read_zone(page) -> str | None:
    """Timezone control value, or None when no such control is on the page."""
    try:
        raw = page.evaluate(
            """() => {
              const vis = e => !!(e.offsetWidth || e.offsetHeight);
              const nodes = [...document.querySelectorAll(
                'select, [role=combobox], [aria-label]')];
              for (const el of nodes) {
                if (!vis(el)) continue;
                const label = ((el.getAttribute('aria-label') || '') + ' '
                  + (el.innerText || '')).toLowerCase();
                if (!(label.includes('time zone') || label.includes('timezone')
                      || label.includes('jerusalem'))) continue;
                const v = (el.value || el.innerText || el.getAttribute('aria-label') || '');
                return v.slice(0, 200);
              }
              return null;
            }""")
    except Exception:  # noqa: BLE001
        return None
    if raw is None:
        return None
    return str(raw)


def _prefer_jerusalem_zone(page) -> str | None:
    """Select a Jerusalem option when a timezone <select> offers one."""
    try:
        picked = page.evaluate(
            """() => {
              for (const sel of document.querySelectorAll('select')) {
                const opt = [...sel.options].find(o => /jerusalem/i.test(o.text));
                if (!opt) continue;
                sel.value = opt.value;
                sel.dispatchEvent(new Event('change', {bubbles: true}));
                return opt.text;
              }
              return null;
            }""")
    except Exception:  # noqa: BLE001
        return None
    if picked:
        return str(picked)
    return _read_zone(page)


# --- browser-bound steps ---------------------------------------------------
# Spotify's description box is a Slate editor. Slate keeps its own selection
# and applies key events against it, and it syncs that selection from the DOM
# on a short throttle. Ctrl+A followed at once by Backspace therefore acts on
# a stale (collapsed) selection and deletes one character; a fill() into a
# contenteditable can no-op without any error. Every step below is followed
# by a readback (text and the editor's own N/4000 counter) before it counts.

SETTLE_MS = 450


def _log(msg: str) -> None:
    print(f"info: {msg}", file=sys.stderr, flush=True)


def _page_count(page) -> int | None:
    return parse_char_count(_body(page))


def _wait_editor_ready(page, desc_box, timeout_ms: int = 90_000) -> None:
    """Visible, attached, contenteditable=true, and stable for a beat."""
    desc_box.wait_for(state="visible", timeout=timeout_ms)
    deadline = timeout_ms // 500
    for _ in range(max(1, deadline)):
        try:
            if desc_box.get_attribute("contenteditable") == "true":
                break
        except Exception:  # noqa: BLE001 - the editor can re-mount under us
            pass
        page.wait_for_timeout(500)
    page.wait_for_timeout(SETTLE_MS)


def _editor_text(desc_box) -> str:
    try:
        return desc_box.inner_text(timeout=5_000) or ""
    except Exception:  # noqa: BLE001
        return ""


def _clear_editor(page, desc_box) -> bool:
    """Select all and delete, with a settle wait between so Slate's selection
    has caught up. True once the editor reads empty."""
    for _ in range(4):
        try:
            desc_box.click(timeout=15_000)
            page.wait_for_timeout(SETTLE_MS)
            page.keyboard.press("Control+A")
            page.wait_for_timeout(SETTLE_MS)
            page.keyboard.press("Backspace")
            page.wait_for_timeout(SETTLE_MS + 150)
        except Exception as e:  # noqa: BLE001
            _log(f"clear attempt failed ({str(e)[:60]})")
            continue
        if editor_is_empty(_editor_text(desc_box), _page_count(page)):
            return True
    return False


def _insert_paste_event(page, desc_box, desc: str) -> None:
    """Dispatch a paste with a text/plain payload; Slate inserts it itself.
    Does not touch the OS clipboard, so it works headless and unfocused."""
    desc_box.evaluate(
        """(el, t) => {
          el.focus();
          const dt = new DataTransfer();
          dt.setData('text/plain', t);
          el.dispatchEvent(new ClipboardEvent('paste',
            {clipboardData: dt, bubbles: true, cancelable: true}));
        }""", desc)


def _insert_clipboard(page, desc_box, desc: str) -> None:
    page.evaluate("async (t) => { await navigator.clipboard.writeText(t); }", desc)
    desc_box.click(timeout=15_000)
    page.wait_for_timeout(SETTLE_MS)
    page.keyboard.press("Control+V")


def _insert_lines(page, desc_box, desc: str) -> None:
    """insert_text per line with Enter between (not char typing: scrambles Hebrew)."""
    desc_box.click(timeout=15_000)
    page.wait_for_timeout(SETTLE_MS)
    lines = desc.splitlines() or [""]
    for i, line in enumerate(lines):
        if line:
            page.keyboard.insert_text(line)
        if i != len(lines) - 1:
            page.keyboard.press("Enter")


def _insert_exec_command(page, desc_box, desc: str) -> None:
    desc_box.evaluate(
        """(el, t) => {
          el.focus();
          const lines = t.split('\\n');
          lines.forEach((l, i) => {
            if (l) document.execCommand('insertText', false, l);
            if (i !== lines.length - 1) document.execCommand('insertParagraph');
          });
        }""", desc)


_DESC_STRATEGIES = (
    ("paste-event", _insert_paste_event),
    ("insert-text-lines", _insert_lines),
    ("clipboard-paste", _insert_clipboard),
    ("exec-command", _insert_exec_command),
)


def _desc_state(page, desc_box, desc: str) -> tuple[bool, str, int | None]:
    got = _editor_text(desc_box)
    count = _page_count(page)
    ok = description_readback_ok(desc, got) and description_count_ok(desc, count)
    return ok, got, count


def _fill_description(page, desc_box, desc: str, attempts: int = 6) -> tuple[bool, str]:
    """Fill the rich-text description and PROVE it landed.

    Returns (ok, text_read_back). Each attempt waits for the editor, clears it
    (with settle waits), inserts with one strategy, then reads the text and
    the N/4000 counter back, and again after a pause so an editor that
    re-mounts and drops the value is caught. Strategies rotate, so a method
    that no-ops once is not repeated forever. ok=False means every attempt
    failed; the caller refuses loudly.
    """
    tag = ""
    try:
        tag = desc_box.evaluate("el => el.tagName.toLowerCase()")
    except Exception:  # noqa: BLE001
        pass
    if tag == "textarea":
        desc_box.fill(desc)
        ok, got, _ = _desc_state(page, desc_box, desc)
        return ok, got
    got = ""
    for n in range(1, attempts + 1):
        name, insert = _DESC_STRATEGIES[(n - 1) % len(_DESC_STRATEGIES)]
        try:
            _wait_editor_ready(page, desc_box)
            if not _clear_editor(page, desc_box):
                _log(f"description attempt {n}: could not clear the editor first; "
                     "inserting over a select-all")
                desc_box.click(timeout=15_000)
                page.wait_for_timeout(SETTLE_MS)
                page.keyboard.press("Control+A")
                page.wait_for_timeout(SETTLE_MS)
            insert(page, desc_box, desc)
        except Exception as e:  # noqa: BLE001
            _log(f"description attempt {n} ({name}) raised: {str(e)[:80]}")
            page.wait_for_timeout(1_000)
            continue
        page.wait_for_timeout(900)
        ok, got, count = _desc_state(page, desc_box, desc)
        if ok:
            page.wait_for_timeout(1_500)  # still there after a re-render?
            ok, got, count = _desc_state(page, desc_box, desc)
        _log(f"description attempt {n} ({name}): counter={count} "
             f"planned_len={len(desc)} ok={ok}")
        if ok:
            return True, got
    return False, got


def _fill_title(page, title_box, title: str, attempts: int = 4) -> bool:
    for n in range(1, attempts + 1):
        try:
            title_box.click(timeout=10_000)
            title_box.fill(title)
            page.wait_for_timeout(SETTLE_MS)
            if titles_match(title, title_box.input_value()):
                return True
        except Exception as e:  # noqa: BLE001
            _log(f"title attempt {n} raised: {str(e)[:80]}")
        page.wait_for_timeout(700)
    return False


def _draft_url(page) -> str | None:
    """The wizard URL once Spotify has given the draft an id."""
    return page.url if re.search(r"/episode/[A-Za-z0-9]+/wizard", page.url or "") else None


def _save_draft_and_close(page) -> bool:
    """Close the wizard through its "Save draft?" dialog so the title and
    description typed so far are kept (an abandoned wizard leaves the draft
    "Untitled"). Never publishes: it only clicks Close then Save draft."""
    try:
        page.get_by_role("button", name=re.compile(r"^close$", re.I)).first.click(timeout=5_000)
        page.wait_for_timeout(1_200)
        page.get_by_role("button", name=re.compile(r"^save draft$", re.I)).first.click(timeout=5_000)
        page.wait_for_timeout(2_500)
        return True
    except Exception as e:  # noqa: BLE001
        _log(f"save-draft dialog not used ({str(e)[:70]})")
        return False


def _scroll_top(page) -> None:
    try:
        page.evaluate("""() => { window.scrollTo(0, 0);
          document.querySelectorAll('*').forEach(e => { if (e.scrollTop > 0) e.scrollTop = 0; }); }""")
    except Exception:  # noqa: BLE001
        pass


def _review_visible(page) -> bool:
    try:
        return bool(page.locator("#publish-date-now, #publish-date-schedule").count()) or \
            "review and publish" in _body(page).lower()
    except Exception:  # noqa: BLE001
        return False


def _advance_to_review(page, timeout_s: int = 180) -> str:
    """Click Next until the Review step shows. Never clicks Schedule or
    Publish. Next stays in a loading state while Spotify processes the upload,
    so this waits up to `timeout_s` instead of giving up after a few clicks.
    Returns the body of the step we stopped on."""
    waited = 0
    while waited < timeout_s * 1000:
        if _review_visible(page):
            break
        try:
            page.evaluate(
                """() => {
                  const vis = e => !!(e.offsetWidth || e.offsetHeight);
                  const b = [...document.querySelectorAll('button')].filter(vis)
                    .find(x => (x.innerText || '').trim() === 'Next' && !x.disabled);
                  if (b) b.click();
                }""")
        except Exception:  # noqa: BLE001
            pass
        page.wait_for_timeout(2_000)
        waited += 2_000
    _scroll_top(page)
    return _body(page)


def _radio_checked(page, radio_id: str) -> bool:
    try:
        return bool(page.locator(f"#{radio_id}").is_checked(timeout=2_000))
    except Exception:  # noqa: BLE001
        return False


def _select_review_radio(page, radio_id: str, matcher) -> bool:
    """Select the Now / Schedule radio on the Review step and verify it stuck.

    The inputs are visually hidden (clicking the input itself is
    intercepted), so the label is clicked; role/label/text selectors with
    Hebrew fallbacks and a scripted last resort follow. Scrolls into view
    first. Returns True only when the radio reads back checked."""
    _scroll_top(page)
    tries = (
        lambda: page.locator(f"label[for='{radio_id}']").first.click(timeout=4_000),
        lambda: page.locator(f"#{radio_id}").check(force=True, timeout=4_000),
        lambda: page.get_by_role("radio", name=re.compile(
            r"^(now|publish now|עכשיו|מיד)$" if radio_id.endswith("now")
            else r"^(schedule|תזמון|תזמן)$", re.I)).first.check(force=True, timeout=4_000),
        lambda: page.get_by_label(re.compile(
            r"^(now|publish now|עכשיו|מיד)$" if radio_id.endswith("now")
            else r"^(schedule|תזמון|תזמן)$", re.I)).first.check(force=True, timeout=4_000),
    )
    for attempt in tries:
        try:
            attempt()
        except Exception:  # noqa: BLE001
            continue
        page.wait_for_timeout(SETTLE_MS)
        if _radio_checked(page, radio_id):
            return True
    # last resort: any visible radio/label whose text matches
    try:
        page.evaluate(
            """(src) => {
              const rx = new RegExp(src, 'i');
              const vis = e => !!(e.offsetWidth || e.offsetHeight);
              const hit = [...document.querySelectorAll(
                'label, [role=radio], input[type=radio]')].find(e => vis(e) &&
                rx.test((e.innerText || e.getAttribute('aria-label') || e.value || '').trim()));
              if (hit) { hit.scrollIntoView({block: 'center'}); hit.click(); }
            }""", matcher.pattern)
    except Exception:  # noqa: BLE001
        pass
    page.wait_for_timeout(SETTLE_MS)
    return _radio_checked(page, radio_id)


def _select_publish_now(page) -> bool:
    return _select_review_radio(page, "publish-date-now", _NOW_LABELS)


def _select_schedule(page) -> bool:
    return _select_review_radio(page, "publish-date-schedule", _SCHEDULE_LABELS)


def _publish_enabled(page) -> bool:
    try:
        return bool(page.evaluate(
            """() => [...document.querySelectorAll('button')].some(b =>
              (b.offsetWidth || b.offsetHeight) && !b.disabled &&
              (b.innerText || '').trim() === 'Publish')"""))
    except Exception:  # noqa: BLE001
        return False


def _wait_upload_ready(page, timeout_s: int = UPLOAD_TIMEOUT_S,
                       stall_s: int = STALL_TIMEOUT_S, shot: str | None = None) -> str:
    """Block until the file finished uploading ("Preview ready", or the Publish
    button turns enabled). Logs progress. Returns "ready", "timeout" or
    "stalled" - never hangs: the percentage has to keep moving, and the whole
    wait is capped (30 min covers a 5 GB file on this box's uplink)."""
    import time
    start = last_move = time.monotonic()
    last_pct: int | None = None
    last_log = 0.0
    while True:
        body = _body(page)
        state, pct = parse_upload_state(body)
        now = time.monotonic()
        if state == "ready" or (state != "uploading" and _publish_enabled(page)):
            _log(f"upload ready after {int(now - start)}s")
            return "ready"
        if pct is not None and pct != last_pct:
            last_pct, last_move = pct, now
        if now - last_log >= 30:
            _log(f"upload {pct if pct is not None else '?'}% "
                 f"({int(now - start)}s elapsed)")
            last_log = now
        if now - start > timeout_s:
            _log(f"upload wait timed out after {timeout_s}s at {last_pct}%")
            return "timeout"
        if now - last_move > stall_s:
            _log(f"upload percentage has not moved for {stall_s}s (at {last_pct}%)")
            return "stalled"
        page.wait_for_timeout(5_000)


def _list_rows(page) -> list[dict]:
    """Rows of the Episodes list: title link href plus the row's text."""
    try:
        return page.evaluate(
            """() => [...document.querySelectorAll('tr, [role=row]')].map(r => {
              const a = r.querySelector("a[href*='/episode/']");
              if (!a) return null;
              return {href: a.getAttribute('href') || '',
                      title: (a.innerText || '').trim(), text: r.innerText || ''};
            }).filter(Boolean)""") or []
    except Exception:  # noqa: BLE001
        return []


def _media_seconds(video: Path) -> int | None:
    import subprocess
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(video)],
            capture_output=True, text=True, timeout=30).stdout.strip()
        return int(round(float(out)))
    except Exception:  # noqa: BLE001
        return None


def _fail_loud(page, ctx, args, status: str, code: int, **extra) -> int:
    """Screenshot, try to keep the draft (titled) and exit non-zero.
    Nothing here clicks Publish or Schedule."""
    try:
        page.screenshot(path=args.shot, full_page=False)
    except Exception:  # noqa: BLE001
        pass
    url = _draft_url(page)
    saved = _save_draft_and_close(page) if url else False
    payload = {"status": status, "screenshot": args.shot,
               "draft_url": url, "draft_saved": saved}
    payload.update(extra)
    try:
        ctx.close()
    except Exception:  # noqa: BLE001
        pass
    return _emit(payload, code)


def _click_commit(page, labels=None) -> str:
    """Click Next, Schedule, or (when allowed) Publish. Returns the label, or ''."""
    try:
        return page.evaluate(
            """(labels) => {
              const vis = e => !!(e.offsetWidth || e.offsetHeight);
              const b = [...document.querySelectorAll('button')].filter(vis)
                .find(x => labels.includes(x.innerText.trim()) && !x.disabled);
              if (!b) return '';
              b.click();
              return b.innerText.trim();
            }""", list(labels or SPOTIFY_COMMIT_LABELS)) or ""
    except Exception:  # noqa: BLE001
        return ""


def _episode_link(page) -> str | None:
    try:
        link = page.locator("a[href*='open.spotify.com/episode/']")
        if link.count():
            return link.first.get_attribute("href")
    except Exception:  # noqa: BLE001
        return None
    return None


def _logged_out_payload() -> dict:
    return {"status": "logged_out",
            "fix": "run upload_spotify.py --login once"}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--login", action="store_true",
                    help="open a headed browser for one-time Spotify login")
    ap.add_argument("--clip", default="episode")
    ap.add_argument("--plan")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry", action="store_true", help="fill + screenshot, no publish")
    g.add_argument("--submit", action="store_true", help="actually schedule")
    ap.add_argument("--shot", default="/tmp/spotify-upload-preview.png")
    ap.add_argument("--upload-timeout-min", type=int, default=UPLOAD_TIMEOUT_S // 60,
                    help="max minutes to wait for the file upload (default 30)")
    ap.add_argument("--wait-upload", action="store_true",
                    help="with --dry: also wait for the upload to finish and report it")
    args = ap.parse_args()
    upload_timeout_s = max(1, args.upload_timeout_min) * 60

    from playwright.sync_api import sync_playwright  # lazy: tests import this file
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            str(PROFILE), channel="chrome", headless=not args.login,
            args=["--disable-blink-features=AutomationControlled"],
            user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/142.0.0.0 Safari/537.36")
        page = ctx.new_page()

        if args.login:
            page.goto(DASH, timeout=60_000)
            print("log in to the show's Spotify for Creators account in the "
                  "opened window; waiting (up to 10 min)...")
            # Two polls in a row. A redirect can flash creators.spotify.com
            # before the login page, and a login form served by that host
            # does not contain the word "login" in the URL.
            stable = 0
            for _ in range(120):
                page.wait_for_timeout(5_000)
                if spotify_session_ready(page.url, _body(page)):
                    stable += 1
                    if stable >= 2:
                        page.wait_for_timeout(1_000)
                        print("logged in - Episodes list is up, session saved")
                        ctx.close()
                        return 0
                else:
                    stable = 0
            print("login not completed", file=sys.stderr)
            ctx.close()
            return 1

        if not (args.plan and (args.dry or args.submit)):
            print("need --plan and one of --dry/--submit", file=sys.stderr)
            return 2
        plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
        post = next((x for x in plan["posts"] if x["clip"] == args.clip), None)
        if not post or not post.get("spotify_title"):
            print(f"error: {args.clip} not in plan or has no 'spotify_title'",
                  file=sys.stderr)
            return 2
        title = " ".join(post["spotify_title"].split())
        desc = post.get("spotify_description", "")
        problems = seo.check("spotify", title, desc)
        age = seo.playbook_age_days()
        if age is None or age > seo.MAX_AGE_DAYS:
            print("warn: SEO playbook missing or older than a month - "
                  "run /sofit-seo refresh first", file=sys.stderr)
        video = CLIPS_DIR / f"{plan['episode']}_{args.clip}.mp4"
        if not video.exists():
            print(f"error: {video} not found", file=sys.stderr)
            ctx.close()
            return 2
        when = jerusalem_when(post["date"], plan["time_local"])
        media_s = _media_seconds(video)

        # The Episodes list first. A rerun after save_not_confirmed must not
        # open the wizard and create a second episode with the same title.
        page.goto(DASH, timeout=60_000)
        page.wait_for_timeout(4_000)
        dash = _body(page)
        if not spotify_session_ready(page.url, dash):
            page.wait_for_timeout(3_000)
            dash = _body(page)
        if not spotify_session_ready(page.url, dash):
            if spotify_wizard_logged_out(page.url, dash) or not spotify_episodes_visible(dash):
                ctx.close()
                return _emit(_logged_out_payload(), 5)
        rows = _list_rows(page)
        listing = classify_listing(rows, title, media_s)
        if not listing["taken"] and not listing["resume"] \
                and not episode_title_listed(dash, title):
            search = page.locator(
                "input[type='search'], input[placeholder*='Search' i], "
                "input[aria-label*='Search' i]")
            if search.count():
                try:
                    search.first.fill(title)
                    page.keyboard.press("Enter")
                    page.wait_for_timeout(2_000)
                    rows = _list_rows(page)
                    listing = classify_listing(rows, title, media_s)
                    # The search box now contains the title, so the page text
                    # would match even with no such row. Drop that one copy.
                    dash = list_text_minus_query(_body(page), title)
                except Exception as e:  # noqa: BLE001
                    print(f"warn: episode search not used ({str(e)[:60]})",
                          file=sys.stderr)
        text_listed = episode_title_listed(dash, title) and not rows
        if listing["taken"] or (text_listed and not listing["resume"]):
            page.screenshot(path=args.shot, full_page=True)
            status, code = spotify_outcome(
                dry=args.dry, seo_problems=problems, readback_failed=[],
                duplicate=True, publish_now=False)
            ctx.close()
            return _emit({"status": status, "title": title, "screenshot": args.shot,
                          "why": listing["why"] or
                                 "this title is already on the Episodes list"}, code)
        resume_href = listing["resume"]

        if problems and args.submit:
            print(f"seo: {'; '.join(problems)}", file=sys.stderr)
            ctx.close()
            return _emit({"status": "seo_refused", "problems": problems}, 7)
        if problems:
            print(f"seo: {'; '.join(problems)}", file=sys.stderr)

        resume_existing = bool(resume_href)
        if resume_existing:
            # Continue the interrupted draft instead of creating a duplicate.
            from urllib.parse import urljoin
            _log(f"resuming existing draft ({listing['why']}): {resume_href}")
            page.goto(urljoin(DASH, resume_href), timeout=60_000)
            page.wait_for_timeout(5_000)
        else:
            page.goto(WIZARD, timeout=60_000)
            page.wait_for_timeout(4_000)
            if spotify_wizard_logged_out(page.url, _body(page)):
                ctx.close()
                return _emit(_logged_out_payload(), 5)
            page.set_input_files("input[type=file]", str(video), timeout=30_000)

        title_box = page.locator("input[name='title'], #title-input").first
        try:
            title_box.wait_for(timeout=120_000)
        except Exception as e:  # noqa: BLE001
            body = _body(page)
            page.screenshot(path=args.shot, full_page=True)
            ctx.close()
            if spotify_wizard_logged_out(page.url, body):
                return _emit(_logged_out_payload(), 5)
            return _emit({"status": "wizard_not_ready", "screenshot": args.shot,
                          "error": str(e)[:120], "resume_existing": resume_existing}, 6)
        if resume_existing:
            # A draft with no media (length 00:00) still needs the file.
            try:
                fi = page.locator("input[type=file]")
                if fi.count() and not page.locator("video, audio").count():
                    fi.first.set_input_files(str(video), timeout=10_000)
                    _log("re-attached episode media on the draft")
            except Exception as e:  # noqa: BLE001
                print(f"warn: draft media attach ({e})", file=sys.stderr)

        # Title first, with a readback: if anything after this fails the
        # draft is saved with this title instead of staying "Untitled".
        if not _fill_title(page, title_box, title):
            return _fail_loud(page, ctx, args, "title_fill_failed", 6,
                              got_title=(_safe_input_value(title_box) or "")[:120])
        desc_box = page.locator(
            "[name='description'] [contenteditable='true'], "
            "div[contenteditable='true'][role='textbox'], textarea[name='description']"
        ).first
        desc_ok, got_desc = _fill_description(page, desc_box, desc)
        if not desc_ok:
            return _fail_loud(
                page, ctx, args, "description_fill_failed", 6,
                got_desc_chars=len(got_desc or ""), planned_chars=len(desc),
                counter=_page_count(page))
        # The description step can re-render the form; make sure the title held.
        if not titles_match(title, _safe_input_value(title_box)):
            if not _fill_title(page, title_box, title):
                return _fail_loud(page, ctx, args, "title_fill_failed", 6)

        num = episode_number(plan["episode"])
        if num:
            try:
                filled = False
                for loc in (
                    page.get_by_label(re.compile("Episode number", re.I)),
                    page.locator("input[name*='episode' i][name*='number' i]"),
                    page.locator("input[placeholder*='Episode number' i]"),
                    page.locator("input[aria-label*='Episode number' i]"),
                ):
                    if loc.count():
                        loc.first.fill(num, timeout=5_000)
                        filled = True
                        break
                if not filled:
                    # JS fallback: label text Episode number -> nearby input
                    filled = bool(page.evaluate(
                        """(n) => {
                          const lab=[...document.querySelectorAll('label,*')].find(e =>
                            /^\\s*Episode number\\s*$/i.test((e.innerText||'').trim())
                            && e.children.length < 3);
                          if (!lab) return false;
                          const root = lab.closest('div') || lab.parentElement;
                          const inp = root && root.querySelector('input');
                          if (!inp) return false;
                          inp.focus(); inp.value = n;
                          inp.dispatchEvent(new Event('input', {bubbles:true}));
                          inp.dispatchEvent(new Event('change', {bubbles:true}));
                          return true;
                        }""", num))
                if not filled:
                    print("warn: episode number not set (no control)", file=sys.stderr)
            except Exception as e:  # noqa: BLE001
                print(f"warn: episode number not set ({str(e)[:60]})", file=sys.stderr)

        # Optional episode cover. No custom cover is the default for the show:
        # a plan "thumbnail" of none/off (or a path that doesn't exist) keeps
        # Spotify's auto-generated frame thumbnails and uploads nothing.
        thumb_opt = post.get("thumbnail")
        no_cover = bool(post.get("no_cover")) or \
            str(thumb_opt or "").strip().lower() in ("none", "no", "off", "false", "no-cover")
        thumb = Path(thumb_opt or CLIPS_DIR / f"{plan['episode']}_episode-cover.jpg").expanduser()
        if not no_cover and thumb.exists():
            try:
                # Common Creators patterns: file input near Cover / Thumbnail text
                page.evaluate(
                    """() => {
                      const vis = e => !!(e.offsetWidth || e.offsetHeight);
                      const lab = [...document.querySelectorAll('button,label,*')].find(e =>
                        vis(e) && /^(cover|thumbnail|artwork)$/i.test((e.innerText||'').trim()));
                      if (lab) { lab.click(); return 'clicked'; }
                      return null;
                    }""")
                page.wait_for_timeout(800)
                fi = page.locator("input[type=file][accept*='image'], input[type=file]")
                # Prefer an image accept input that is not the video upload
                n = fi.count()
                for i in range(n):
                    acc = fi.nth(i).get_attribute("accept") or ""
                    if "image" in acc or i == n - 1:
                        try:
                            fi.nth(i).set_input_files(str(thumb), timeout=5_000)
                            print(f"thumbnail: {thumb.name}", file=sys.stderr)
                            break
                        except Exception:
                            continue
            except Exception as e:  # noqa: BLE001
                print(f"warn: thumbnail not set ({str(e)[:60]})", file=sys.stderr)
        else:
            _log("no custom cover: keeping Spotify's generated thumbnails")

        allow_publish_now = str(post.get("publish_mode") or "").strip().lower() in (
            "now", "publish_now", "public_now")

        got_title = _safe_input_value(title_box)
        got_desc = _editor_text(desc_box) or got_desc

        # Details-step shot BEFORE Review (Navot 2026-11-05): Review truncates
        # chapters; the full description + episode number + cover live here.
        details_shot = str(Path(args.shot).with_name(
            Path(args.shot).stem + "-details" + Path(args.shot).suffix))
        try:
            if desc_box.count():
                desc_box.scroll_into_view_if_needed()
            page.wait_for_timeout(400)
            page.screenshot(path=details_shot, full_page=True)
            print(f"details_shot: {details_shot}", file=sys.stderr)
        except Exception as e:  # noqa: BLE001
            print(f"warn: details screenshot failed ({e})", file=sys.stderr)
            details_shot = ""

        # Episode-number readback for the dry report
        got_episode = ""
        try:
            for loc in (
                page.get_by_label(re.compile("Episode number", re.I)),
                page.locator("input[name*='episode' i][name*='number' i]"),
                page.locator("input[placeholder*='Episode number' i]"),
                page.locator("input[aria-label*='Episode number' i]"),
            ):
                if loc.count():
                    got_episode = loc.first.input_value()
                    break
        except Exception:  # noqa: BLE001
            got_episode = ""

        # Publish-now / Schedule live on the REVIEW step (the "Now" / "Schedule"
        # radios sit at the top of "Review and publish"), not on Details. Selecting
        # them before Next never found a control (WS221/WS222). Advance first.
        review = _advance_to_review(page)
        if not _review_visible(page):
            return _fail_loud(page, ctx, args, "review_step_not_reached", 6)
        got_date, got_time = "", ""
        zone_label: str | None = None
        now_selected = False
        try:
            if allow_publish_now:
                now_selected = _select_publish_now(page)
                if not now_selected:
                    raise RuntimeError("Now radio did not read back checked")
                _log("Now radio selected (verified)")
            else:
                if not _select_schedule(page):
                    raise RuntimeError("Schedule radio did not read back checked")
                page.wait_for_timeout(800)
                date_loc = page.locator(
                    "input[type='date'], input[type='datetime-local'], "
                    "input[name*='date' i]")
                time_loc = page.locator("input[type='time'], input[name*='time' i]")
                if not date_loc.count():
                    raise RuntimeError("no date input")
                date_el = date_loc.first
                date_type = _input_type(date_el)
                date_el.fill(input_fill_value(date_type, when, "date"))
                if date_type != "datetime-local":
                    if not time_loc.count():
                        raise RuntimeError("no time input")
                    time_el = time_loc.first
                    time_el.fill(input_fill_value(_input_type(time_el), when, "time"))
                    got_time = time_el.input_value()
                page.keyboard.press("Tab")
                got_date = date_el.input_value()
                if date_type == "datetime-local":
                    got_time = ""
                zone_label = _prefer_jerusalem_zone(page)
        except Exception as e:  # noqa: BLE001
            print(f"warn: schedule/publish-now not set ({str(e)[:80]})", file=sys.stderr)
        review = _body(page)

        mode = _selected_publish_mode(page)
        publish_now = publish_now_selected(mode, review) or allow_publish_now
        # The editor was read (strictly) before Next. The Review card flattens
        # newlines, so it is only a fallback.
        if not description_readback_ok(desc, got_desc) and description_flat_ok(desc, review):
            got_desc = review
        zone_state = zone_is_jerusalem(zone_label)
        if allow_publish_now:
            checks = {
                "title": titles_match(title, got_title),
                "description": description_readback_ok(desc, got_desc)
                               or description_flat_ok(desc, got_desc),
                "publish_now_control": now_selected and mode == "now",
                # schedule N/A for publish-now
            }
        else:
            checks = {
                "title": titles_match(title, got_title),
                "description": description_readback_ok(desc, got_desc)
                               or description_flat_ok(desc, got_desc),
                "schedule": schedule_inputs_match(got_date, got_time, when)
                            and review_shows_when(review, when)
                            and zone_state is not False,
            }
        bad = [k for k, ok in checks.items() if not ok]
        if (not allow_publish_now) and zone_state is False and "schedule" not in bad:
            bad.append("schedule")

        upload_note = None
        if args.dry and args.wait_upload:
            upload_note = _wait_upload_ready(page, upload_timeout_s, shot=args.shot)
            if upload_note != "ready":
                return _fail_loud(page, ctx, args, f"upload_{upload_note}", 6,
                                  why="the episode file did not finish uploading")
        page.screenshot(path=args.shot, full_page=True)

        status, code = spotify_outcome(
            dry=args.dry, seo_problems=problems, readback_failed=bad,
            duplicate=False, publish_now=publish_now,
            allow_publish_now=allow_publish_now)
        if status != "ready_to_commit":
            payload = {
                "status": status, "failed": bad, "screenshot": args.shot,
                "details_screenshot": details_shot or None,
                "seo_problems": problems, "publish_now": publish_now,
                "now_selected": now_selected,
                "draft_url": _draft_url(page),
                "resumed_draft": resume_existing,
                "upload": upload_note,
                "when": when.isoformat(timespec="minutes"),
                "timezone": "Asia/Jerusalem",
                "timezone_seen": zone_label,
                "got_date": got_date, "got_time": got_time,
                "got_title": (got_title or "")[:120],
                "got_episode": got_episode,
                "got_desc_chars": len(got_desc or ""),
                "got_desc_lines": len((got_desc or "").splitlines()),
                "got_desc_chapters": [
                    ln for ln in (got_desc or "").splitlines()
                    if ln[:5].replace(":", "").isdigit() or (
                        len(ln) > 4 and ln[0].isdigit() and ":" in ln[:5])
                ][:12],
            }
            if status in ("readback_refused", "dry_readback_failed") and not args.dry:
                _save_draft_and_close(page)
            ctx.close()
            return _emit(payload, code)

        # ---- --submit, everything read back ----
        if allow_publish_now:
            return _publish_now_and_confirm(
                page, ctx, args, title, post, plan, upload_timeout_s)

        # Schedule: Next, then Schedule. Publish is never clicked for a
        # scheduled episode: a "publish now" radio selected here means stop.
        commit_labels = SPOTIFY_COMMIT_LABELS
        for _ in range(360):  # up to ~45 min for a multi-GB episode file
            if not in_wizard(page.url) and "/episodes" in page.url:
                break
            mode = _selected_publish_mode(page)
            if publish_now_selected(mode, _body(page)):
                page.screenshot(path=args.shot, full_page=True)
                ctx.close()
                return _emit({"status": "publish_now_refused",
                              "screenshot": args.shot}, 6)
            clicked = _click_commit(page, commit_labels)
            if not clicked:
                page.wait_for_timeout(5_000)
            else:
                page.wait_for_timeout(15_000)

        # Confirm on the Episodes list, not on the wizard. The schedule step
        # already says "scheduled for" while the episode is still a draft.
        committed = False
        link = None
        for _ in range(5):
            if in_wizard(page.url) or "/episodes" not in page.url:
                page.goto(DASH, timeout=60_000)
            page.wait_for_timeout(4_000)
            body = _body(page)
            link = _episode_link(page)
            if spotify_committed(page.url, body, title, when, link):
                committed = True
                break
            try:
                page.reload(timeout=60_000)
            except Exception:  # noqa: BLE001
                pass
        page.screenshot(path=args.shot, full_page=False)
        if not committed:
            ctx.close()
            return _emit({"status": "save_not_confirmed", "screenshot": args.shot,
                          "why": "Episodes list did not show this title on the "
                                 "scheduled date"}, 6)
        import autolog
        out = {"status": "submitted", "clip": args.clip,
               "when": when.isoformat(timespec="minutes"), "post_url": link,
               "timezone": "Asia/Jerusalem"}
        out.update(autolog.log(args.plan, args.clip, "spotify", link))
        print(json.dumps(out, ensure_ascii=False))
        ctx.close()
        return 0


def _safe_input_value(loc) -> str:
    try:
        return loc.input_value(timeout=3_000)
    except Exception:  # noqa: BLE001
        return ""


def _publish_now_and_confirm(page, ctx, args, title: str, post: dict, plan: dict,
                             upload_timeout_s: int) -> int:
    """Publish now: the plan asked for it (publish_mode=now) and --submit was
    given. Order matters: the file must finish uploading (Publish is greyed
    until then), the Now radio must still read back checked (a re-render can
    clear it), only then Publish. Fails loudly with a screenshot on any hang."""
    result = _wait_upload_ready(page, upload_timeout_s, shot=args.shot)
    if result != "ready":
        return _fail_loud(page, ctx, args, f"upload_{result}", 6,
                          why="the episode file did not finish uploading; "
                              "nothing was published")
    if not _radio_checked(page, "publish-date-now") and not _select_publish_now(page):
        return _fail_loud(page, ctx, args, "publish_now_control_missing", 6)
    page.screenshot(path=str(Path(args.shot).with_name(
        Path(args.shot).stem + "-before-publish" + Path(args.shot).suffix)),
        full_page=False)
    clicks = 0
    for _ in range(6):
        if not in_wizard(page.url):
            break
        if clicks < 3 and _publish_enabled(page):
            if _click_commit(page, ("Publish",)):
                clicks += 1
        page.wait_for_timeout(8_000)
    if not clicks:
        return _fail_loud(page, ctx, args, "publish_button_not_clickable", 6)
    committed = False
    link = None
    for _ in range(8):
        page.goto(DASH, timeout=60_000)
        page.wait_for_timeout(4_000)
        if published_row_ok(_list_rows(page), title):
            committed = True
            link = _episode_link(page)
            break
        page.wait_for_timeout(8_000)
    page.screenshot(path=args.shot, full_page=False)
    if not committed:
        ctx.close()
        return _emit({"status": "save_not_confirmed", "screenshot": args.shot,
                      "why": "Episodes list does not show this title as "
                             "Published after clicking Publish"}, 6)
    import autolog
    out = {"status": "submitted", "clip": args.clip, "published": "now",
           "post_url": link, "timezone": "Asia/Jerusalem"}
    out.update(autolog.log(args.plan, args.clip, "spotify", link))
    print(json.dumps(out, ensure_ascii=False))
    ctx.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
