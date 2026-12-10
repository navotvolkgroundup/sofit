"""Readback and gate decisions for the YouTube and Spotify episode uploaders.

The uploaders drive a logged-in browser, so these tests stay on the pure
decisions: date and time values, whether a dry run would be a refusal,
chapter-line readback, and when it is safe to close the browser.
"""
import importlib.util
import sys
from pathlib import Path

_PUBLISH = Path(__file__).resolve().parents[1] / "scripts" / "publish"


def _load(name: str):
    src = _PUBLISH / f"{name}.py"
    # seo.py is a sibling import inside the uploaders.
    sys.path.insert(0, str(_PUBLISH))
    spec = importlib.util.spec_from_file_location(name, src)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


sp = _load("upload_spotify")
yt = _load("upload_youtube")
al = _load("autolog")

WHEN = sp.jerusalem_when("2026-10-30", "22:30")
TITLE = "וויקלי סינק | פרק 214"


def test_spotify_date_and_time_inputs_use_iso_not_locale_strings():
    assert sp.input_fill_value("date", WHEN, "date") == "2026-10-30"
    assert sp.input_fill_value("time", WHEN, "time") == "22:30"
    assert sp.input_fill_value("datetime-local", WHEN, "date") == "2026-10-30T22:30"
    assert sp.input_fill_value("text", WHEN, "time") == "22:30"
    assert "/" not in sp.input_fill_value("date", WHEN, "date")
    assert "PM" not in sp.input_fill_value("time", WHEN, "time")
    # Wall clock, not UTC. 22:30 in Jerusalem must not become 19:30 or 20:30.
    assert (WHEN.hour, WHEN.minute, WHEN.day) == (22, 30, 30)
    assert WHEN.utcoffset().total_seconds() in (2 * 3600, 3 * 3600)


def test_spotify_schedule_readback_compares_the_input_values():
    assert sp.schedule_inputs_match("2026-10-30", "22:30", WHEN)
    assert sp.schedule_inputs_match("2026-10-30", "22:30:00", WHEN)
    assert sp.schedule_inputs_match("2026-10-30", "10:30 PM", WHEN)
    assert sp.schedule_inputs_match("2026-10-30T22:30", "", WHEN)
    # The old fill strings are not a match, and neither is a different clock.
    assert not sp.schedule_inputs_match("10/30/2026", "10:30 PM", WHEN)
    assert not sp.schedule_inputs_match("2026-10-30", "10:30 AM", WHEN)
    assert not sp.schedule_inputs_match("", "", WHEN)


def test_spotify_review_and_timezone():
    text = "Review\nOctober 30, 2026\n10:30 PM\n" + TITLE
    assert sp.review_shows_when(text, WHEN)
    assert sp.date_visible("Scheduled for Oct 30, 2026", WHEN)
    assert not sp.date_visible("Scheduled for Oct 31, 2026", WHEN)
    assert sp.zone_is_jerusalem(None) is None
    assert sp.zone_is_jerusalem("") is None
    assert sp.zone_is_jerusalem("Asia/Jerusalem (GMT+2)") is True
    assert sp.zone_is_jerusalem("America/New_York") is False


def test_publish_now_label_alone_does_not_refuse():
    # The "Publish now" radio stays visible while Schedule is selected.
    assert not sp.publish_now_selected("", "Publish now\nSchedule")
    assert not sp.publish_now_selected("schedule", "Publish now")
    assert sp.publish_now_selected("now", "Scheduled for October 30, 2026")
    assert sp.publish_now_selected("", "This episode will be published immediately")


def test_description_readback_requires_each_chapter_on_its_own_line():
    planned = "פתיחה\n\n0:00 פתיחה\n3:10 נושא\n12:40 סיום\n\n#פודקאסט #הייטק"
    assert sp.description_readback_ok(planned, planned)
    merged = "פתיחה\n\n0:00 פתיחה 3:10 נושא 12:40 סיום\n\n#פודקאסט #הייטק"
    assert not sp.description_readback_ok(planned, merged)
    assert not sp.description_readback_ok(planned, planned.replace("#הייטק", "#אחר"))
    # A leading bidi mark on an otherwise intact chapter line still matches.
    marked = planned.replace("0:00", "\u200f0:00")
    assert sp.description_readback_ok(planned, marked)


def test_wizard_scheduled_for_is_not_a_commit():
    wizard = "https://creators.spotify.com/pod/dashboard/episode/wizard"
    dash = "https://creators.spotify.com/pod/dashboard/episodes"
    listed = f"{TITLE}\nOctober 30, 2026\n10:30 PM"
    wizard_copy = f"scheduled for October 30, 2026 at 10:30 PM\n{TITLE}"
    link = "https://open.spotify.com/episode/abc"
    assert not sp.spotify_committed(wizard, wizard_copy, TITLE, WHEN, None)
    # A link rendered inside the wizard is not a commit either.
    assert not sp.spotify_committed(wizard, listed, TITLE, WHEN, link)
    assert sp.spotify_committed(dash, listed, TITLE, WHEN, None)
    # The date has to sit next to this title. A date elsewhere on the page
    # (chrome, a different row) is not this episode's schedule.
    far = TITLE + (" x" * 500) + "\nOctober 30, 2026"
    assert not sp.spotify_committed(dash, far, TITLE, WHEN, None)
    assert sp.spotify_committed(
        "https://creators.spotify.com/pod/show/done", listed, TITLE, WHEN, link)
    assert not sp.spotify_committed(dash, f"{TITLE}\nOctober 31, 2026", TITLE, WHEN, None)
    assert not sp.spotify_committed(dash, "October 30, 2026", TITLE, WHEN, link)


def test_duplicate_title_ignores_the_search_box():
    assert sp.episode_title_listed(f"row {TITLE} scheduled", TITLE)
    only_the_box = f"Search {TITLE} no results"
    assert not sp.episode_title_listed(sp.list_text_minus_query(only_the_box, TITLE), TITLE)
    box_and_row = f"Search {TITLE} {TITLE} October 30"
    assert sp.episode_title_listed(sp.list_text_minus_query(box_and_row, TITLE), TITLE)


def test_spotify_login_waits_for_the_episodes_list():
    dash = "https://creators.spotify.com/pod/dashboard/episodes"
    assert not sp.spotify_session_ready(dash, "")
    assert not sp.spotify_session_ready("https://accounts.spotify.com/en/login", "Episodes")
    assert not sp.spotify_session_ready(
        "https://creators.spotify.com/pod/login", "Log in to Spotify")
    assert not sp.spotify_session_ready(dash, "Log in to Spotify\nEmail or username")
    assert sp.spotify_session_ready(dash, "Episodes\nNew episode")
    assert sp.spotify_session_ready(dash, "פרקים\nפרק חדש")
    assert sp.spotify_wizard_logged_out(
        "https://creators.spotify.com/pod/dashboard", "Log in to Spotify to continue")
    assert not sp.spotify_wizard_logged_out(
        "https://creators.spotify.com/pod/dashboard/episode/wizard", "Title\nDescription")


def test_spotify_outcome_refuses_before_a_schedule_click():
    ok = dict(seo_problems=[], readback_failed=[], duplicate=False, publish_now=False)
    assert sp.spotify_outcome(dry=True, **ok) == ("dry_ok", 0)
    assert sp.spotify_outcome(dry=False, **ok) == ("ready_to_commit", 0)
    assert sp.spotify_outcome(dry=False, **{**ok, "seo_problems": ["x"]}) == ("seo_refused", 7)
    assert sp.spotify_outcome(dry=True, **{**ok, "seo_problems": ["x"]}) == ("dry_refused", 7)
    assert sp.spotify_outcome(
        dry=True, **{**ok, "readback_failed": ["description"]}) == ("dry_readback_failed", 6)
    assert sp.spotify_outcome(
        dry=False, **{**ok, "readback_failed": ["schedule"]}) == ("readback_refused", 6)
    assert sp.spotify_outcome(dry=False, **{**ok, "duplicate": True}) == ("duplicate_refused", 6)
    assert sp.spotify_outcome(
        dry=False, **{**ok, "publish_now": True}) == ("publish_now_refused", 6)
    assert sp.SPOTIFY_COMMIT_LABELS == ("Next", "Schedule")
    src = (_PUBLISH / "upload_spotify.py").read_text(encoding="utf-8")
    assert "episode (is )?(scheduled|published)" not in src
    assert "['Next','Schedule','Publish']" not in src
    assert '["Next", "Schedule", "Publish"]' not in src


def test_youtube_long_form_dry_matches_what_submit_would_refuse():
    ok = dict(seo_problems=[], tags_planned="abcd", tags_committed=4,
              date_ok=True, time_ok=True, thumbnail_set=True)
    assert yt.youtube_long_form_blocker(**ok) is None
    assert yt.youtube_long_form_blocker(**{**ok, "seo_problems": ["no title"]}) == "seo_refused"
    assert yt.youtube_long_form_blocker(**{**ok, "date_ok": False}) == "schedule_readback_refused"
    assert yt.youtube_long_form_blocker(**{**ok, "time_ok": False}) == "schedule_readback_refused"
    assert yt.youtube_long_form_blocker(**{**ok, "tags_committed": 0}) == "tags_not_committed"
    assert yt.youtube_long_form_blocker(**{**ok, "thumbnail_set": False}) == "thumbnail_not_set"
    # Shorts stay dry_ok even if a long-form blocker would fire.
    assert yt.youtube_dry_decision(False, "seo_refused") == ("dry_ok", 0)
    assert yt.youtube_dry_decision(True, None) == ("dry_ok", 0)
    assert yt.youtube_dry_decision(True, "seo_refused") == ("dry_refused", 7)
    assert yt.youtube_dry_decision(True, "tags_not_committed") == ("dry_refused", 7)
    assert yt.youtube_dry_decision(True, "schedule_readback_refused") == ("dry_refused", 6)
    assert yt.youtube_dry_decision(True, "thumbnail_not_set") == ("dry_refused", 6)


def test_youtube_tags_refuse_under_80_percent_of_planned():
    assert not yt.tags_committed_enough("a" * 100, 79)
    assert yt.tags_committed_enough("a" * 100, 80)
    assert not yt.tags_committed_enough("a" * 100, 0)
    assert not yt.tags_committed_enough("", 0)
    # The typed cap is 495, so a longer plan is judged against that.
    assert yt.tags_committed_enough("a" * 600, 396)
    assert not yt.tags_committed_enough("a" * 600, 395)


def test_youtube_schedule_readback_requires_the_year():
    label = yt._date_label("2026-10-30")
    want_time = yt._ampm("22:30")
    assert yt.youtube_schedule_readback_ok(
        f"Schedule {label} {want_time}", want_time, "2026-10-30", want_time) == (True, True)
    month_day = label.split(",")[0]
    assert yt.youtube_schedule_readback_ok(
        f"Schedule {month_day} {want_time}", want_time, "2026-10-30", want_time)[0] is False
    assert yt.youtube_schedule_readback_ok(
        f"Schedule {label.replace('2026', '2027')} 9:00 AM",
        "9:00 AM", "2026-10-30", want_time) == (False, False)


def test_youtube_thumbnail_is_scoped_and_under_2mb():
    assert yt.thumbnail_precheck(False, 0) == "missing"
    assert yt.thumbnail_precheck(True, 0) == "empty"
    assert yt.thumbnail_precheck(True, 2 * 1024 * 1024) == "over_2mb"
    assert yt.thumbnail_precheck(True, 2 * 1024 * 1024 - 1) is None
    assert yt.thumbnail_landed("https://auto", "blob:custom", "") is True
    assert yt.thumbnail_landed("https://auto", "https://auto", "") is False
    assert yt.thumbnail_landed("https://auto", "blob:custom", "Couldn't upload") is False
    assert yt.thumbnail_landed("https://auto", "", "") is False
    src = (_PUBLISH / "upload_youtube.py").read_text(encoding="utf-8")
    code = "\n".join(line for line in src.splitlines()
                     if not line.strip().startswith("#"))
    assert "input#file-loader" not in code
    assert "ytcp-thumbnails-compact-editor-uploader" in code


def test_youtube_close_waits_for_upload_and_checks():
    assert yt.youtube_progress_flags("Uploading 40% ... 12 minutes left") == (False, False, True)
    upload_done, checks_done, still = yt.youtube_progress_flags(
        "Upload complete. Checks complete. No issues found.")
    assert upload_done and checks_done and not still
    assert yt.youtube_safe_to_close(
        "Video scheduled", saw_upload_complete=True, saw_checks_complete=True)
    assert not yt.youtube_safe_to_close(
        "Video scheduled", saw_upload_complete=False, saw_checks_complete=False)
    # Remembered flags do not excuse a dialog that is still uploading.
    assert not yt.youtube_safe_to_close(
        "Uploading 12%", saw_upload_complete=True, saw_checks_complete=True)
    assert yt.youtube_safe_to_close(
        "Processing HD version. No issues found.",
        saw_upload_complete=False, saw_checks_complete=False)
    assert "Publish" not in yt.LONG_FORM_COMMIT_LABELS
    assert yt.SHORTS_COMMIT_LABELS == ("Schedule", "Save", "Publish")
    assert yt.commit_labels(False) == yt.SHORTS_COMMIT_LABELS
    assert yt.commit_labels(True) == yt.LONG_FORM_COMMIT_LABELS


def test_autolog_passes_a_hook_for_the_full_episode():
    assert al.episode_log_hook("clip-1", "youtube", {"youtube": "x"}) is None
    assert al.episode_log_hook("episode", "spotify", {"spotify_title": "כותרת"}) == "כותרת"
    assert al.episode_log_hook("episode", "youtube", {"youtube": "כותרת"}) == "כותרת"
    assert al.episode_log_hook("WS214_episode", "youtube", {}) == "full episode"


def test_autolog_python_honors_override_then_known_layouts(monkeypatch, tmp_path):
    """$SOFIT_PY, then the Mac checkout venv, then ~/tools/sofit-venv.

    A missing override falls through. No candidate is a hard-coded username.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("SOFIT_PY", raising=False)
    monkeypatch.setattr(al.shutil, "which", lambda _name: None)
    mac = tmp_path / "src" / "hebrew-chapters" / ".venv" / "bin" / "python"
    tools = tmp_path / "tools" / "sofit-venv" / "bin" / "python"
    mac.parent.mkdir(parents=True)
    tools.parent.mkdir(parents=True)
    mac.write_text("mac", encoding="utf-8")
    tools.write_text("tools", encoding="utf-8")

    assert al.sofit_python() == mac
    mac.unlink()
    assert al.sofit_python() == tools
    tools.unlink()
    assert al.sofit_python() == Path(al.sys.executable)

    override = tmp_path / "override" / "python"
    override.parent.mkdir()
    override.write_text("override", encoding="utf-8")
    mac.write_text("mac", encoding="utf-8")
    monkeypatch.setenv("SOFIT_PY", str(override))
    assert al.sofit_python() == override
    monkeypatch.setenv("SOFIT_PY", str(tmp_path / "missing"))
    assert al.sofit_python() == mac
    assert "/home/box" not in " ".join(str(p) for p in al.sofit_py_candidates())


def test_youtube_selects_text_in_the_dom_not_with_a_mac_chord():
    assert "selectNodeContents" in yt.SELECT_TEXTBOX_JS
    assert yt.SELECT_INPUT_JS == "el => el.select()"
    src = (_PUBLISH / "upload_youtube.py").read_text(encoding="utf-8")
    code = "\n".join(line for line in src.splitlines()
                     if not line.strip().startswith("#"))
    assert "Meta+A" not in code
    assert "Control+A" not in code
    assert "SELECT_TEXTBOX_JS" in code
    assert "SELECT_INPUT_JS" in code


# --- Spotify wizard robustness (WS221 hang, WS222 empty description) ----------

PLANNED_DESC = "פתיחה\n\n0:00 פתיחה\n3:10 נושא\n12:40 סיום\n\n#פודקאסט #הייטק"


def test_strict_readback_still_rejects_merged_chapters_but_review_card_is_flat():
    merged = "פתיחה 0:00 פתיחה 3:10 נושא 12:40 סיום #פודקאסט #הייטק"
    assert not sp.description_readback_ok(PLANNED_DESC, merged)
    # Only the Review card, which flattens newlines, may use the loose check.
    assert sp.description_flat_ok(PLANNED_DESC, merged)
    assert not sp.description_flat_ok(PLANNED_DESC, "")
    assert not sp.description_flat_ok(PLANNED_DESC, merged.replace("3:10 נושא", ""))
    assert not sp.description_flat_ok(PLANNED_DESC, merged.replace("#הייטק", "#אחר"))


def test_editor_counter_and_upload_state_parsers():
    assert sp.parse_char_count("Description\n0 / 4000\nThumbnails") == 0
    assert sp.parse_char_count("x 1,499 / 4000") == 1499
    assert sp.parse_char_count("53 / 200\n0 / 4000") == 0
    assert sp.parse_char_count("no counter") is None
    assert sp.parse_upload_state("Uploading (54%)\nAbout 18 seconds") == ("uploading", 54)
    assert sp.parse_upload_state("Preview ready!") == ("ready", 100)
    assert sp.parse_upload_state("Review and publish") == ("unknown", None)
    # An empty editor reads as 0 even though the page looks normal: refuse it.
    assert not sp.description_count_ok(PLANNED_DESC, 0)
    assert sp.description_count_ok(PLANNED_DESC, len(PLANNED_DESC))
    assert sp.description_count_ok(PLANNED_DESC, None)
    assert sp.editor_is_empty("What else do you want your audience to know?", None)
    assert sp.editor_is_empty("\ufeff", 0)
    assert not sp.editor_is_empty("hello", 5)


def test_episodes_list_classification_resumes_drafts_and_refuses_duplicates():
    t = "כותרת | פרק 222"

    def row(title, status, length, href="/pod/show/X/episode/ID/wizard"):
        return {"href": href, "title": title,
                "text": f"{title}\n\t\n{status}\n\t\n12/10/26\n\tVideo\t{length}\t0\t0"}

    assert sp.media_seconds("53:20") == 3200 and sp.media_seconds("01:14:04") == 4444
    assert sp.media_seconds("x") is None
    # Published/scheduled with this title: never create a second one.
    assert sp.classify_listing([row(t, "Published", "53:20", "/e/ID/details")], t, 3200)["taken"]
    assert sp.classify_listing([row(t, "Scheduled", "53:20")], t, 3200)["taken"]
    # A draft with this title is resumed.
    got = sp.classify_listing([row(t, "Draft", "53:20", "/e/D1/wizard")], t, 3200)
    assert got["resume"] == "/e/D1/wizard" and not got["taken"]
    # An interrupted run leaves "Untitled" with the media length: resume it, newest first.
    rows = [row("Untitled", "Draft", "53:19", "/e/D2/wizard"),
            row("Untitled", "Draft", "00:06", "/e/D3/wizard")]
    assert sp.classify_listing(rows, t, 3200)["resume"] == "/e/D2/wizard"
    # Another draft of a different length is somebody else's: leave it alone.
    assert sp.classify_listing([row("Untitled", "Draft", "00:06", "/e/D3/wizard")],
                               t, 3200)["resume"] is None
    assert sp.classify_listing([row("Other episode", "Draft", "53:20")], t, 3200)["resume"] is None
    # A title that merely says "draft" is not a draft.
    tricky = "A draft of the future"
    assert sp.classify_listing([row(tricky, "Published", "10:00", "/e/P/details")],
                               tricky, 600)["taken"]
    assert sp.published_row_ok([row(t, "Published", "53:20")], t)
    assert not sp.published_row_ok([row(t, "Draft", "53:20")], t)


def test_wizard_url_with_or_without_draft_id():
    base = "https://creators.spotify.com/pod/show/SHOW"
    assert sp.in_wizard("https://creators.spotify.com/pod/dashboard/episode/wizard")
    assert sp.in_wizard(f"{base}/episode/2JtVd7y5fpi3nPY2jIPvgv/wizard")
    assert not sp.in_wizard(f"{base}/episodes")
    assert not sp.in_wizard(f"{base}/episode/2JtVd7y5fpi3nPY2jIPvgv/details")
    wiz_id = f"{base}/episode/abc/wizard"
    assert not sp.spotify_committed(wiz_id, f"{TITLE}\nOctober 30, 2026", TITLE, WHEN, None)


def test_radio_labels_have_hebrew_fallbacks():
    assert sp.label_is_now("Now") and sp.label_is_now(" עכשיו ")
    assert not sp.label_is_now("Schedule")
    assert sp.label_is_schedule("Schedule") and sp.label_is_schedule("תזמון")


class _Kbd:
    def __init__(self, box):
        self.box = box

    def press(self, key):
        if key == "Backspace" and self.box.selected:
            self.box.text, self.box.selected = "", False
        elif key == "Control+A":
            self.box.selected = True
        elif key == "Enter":
            self.box.text += "\n"

    def insert_text(self, t):
        self.box.text += t


class _Box:
    """A contenteditable whose first `noop` programmatic inserts do nothing
    (the silent fill() no-op that left WS222's description at 0/4000)."""

    def __init__(self, noop=0, text=""):
        self.text, self.noop, self.selected = text, noop, False

    def wait_for(self, **kw): pass
    def get_attribute(self, name): return "true"
    def click(self, **kw): pass
    def inner_text(self, **kw): return self.text

    def evaluate(self, script, arg=None):
        if arg is None:
            return "div"
        if self.noop:
            self.noop -= 1
        else:
            self.text = arg
        return None


class _Page:
    def __init__(self, box):
        self.box = box
        self.keyboard = _Kbd(box)

    def wait_for_timeout(self, ms): pass
    def inner_text(self, sel): return f"Description\n{len(self.box.text)} / 4000\n"
    def evaluate(self, script, arg=None): raise RuntimeError("no clipboard")


def test_description_fill_retries_a_silent_noop_and_verifies(capsys):
    box = _Box(noop=1)
    ok, got = sp._fill_description(_Page(box), box, PLANNED_DESC)
    assert ok and got == PLANNED_DESC
    assert "attempt 1" in capsys.readouterr().err


def test_description_fill_refuses_when_every_attempt_lands_nothing():
    box = _Box(noop=99)
    page = _Page(box)
    page.keyboard.insert_text = lambda t: None  # the keyboard path swallows it too
    ok, got = sp._fill_description(page, box, PLANNED_DESC, attempts=4)
    assert not ok and got == ""


def test_description_fill_replaces_leftover_text_instead_of_appending():
    box = _Box(text="old leftover")
    ok, got = sp._fill_description(_Page(box), box, PLANNED_DESC)
    assert ok and got == PLANNED_DESC


def test_upload_wait_logs_progress_and_stops_on_ready_stall_and_timeout(monkeypatch, capsys):
    import time

    class Clock:
        now = 0.0

    monkeypatch.setattr(time, "monotonic", lambda: Clock.now)

    class P:
        def __init__(self, bodies):
            self.bodies = bodies
            self.i = 0

        def wait_for_timeout(self, ms):
            Clock.now += ms / 1000
            self.i += 1

        def inner_text(self, sel):
            return self.bodies[min(self.i, len(self.bodies) - 1)]

        def evaluate(self, script, *a):
            return False  # Publish never enabled by itself

    Clock.now = 0.0
    assert sp._wait_upload_ready(
        P(["Uploading (10%)", "Uploading (54%)", "Preview ready!"]), 600, 300) == "ready"
    Clock.now = 0.0
    assert sp._wait_upload_ready(P(["Uploading (54%)"]), 600, 120) == "stalled"
    Clock.now = 0.0
    moving = [f"Uploading ({i}%)" for i in range(1, 99)]
    assert sp._wait_upload_ready(P(moving), 60, 600) == "timeout"
    assert "upload" in capsys.readouterr().err
