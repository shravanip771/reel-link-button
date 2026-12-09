"""Flask app: a fake Reels feed with a "Get link + Follow" button, a DM inbox, and an analytics dashboard.

Independent student prototype with synthetic data. Not affiliated with Instagram or Meta.
"""
from __future__ import annotations

import os

from flask import Flask, jsonify, render_template, request

import database
import metrics
import ranking
import seed
from util import iso, now_utc

VIEWER_ID = 1  # the demo viewer ("you")

KEYWORDS = {
    "study.with.sneha": "NOTES",
    "quickdeals.store": "DEAL",
    "giveaway.king": "ENTER",
}


def _reel_keyword(handle: str) -> str:
    return KEYWORDS.get(handle, "LINK")


def create_app(db_path: str | None = None) -> Flask:
    app = Flask(__name__)
    base = os.path.dirname(os.path.abspath(__file__))
    app.config["DB_PATH"] = db_path or os.environ.get("REEL_DB") or os.path.join(base, "reels.db")
    path = app.config["DB_PATH"]
    if not os.path.exists(path) or not database.schema_is_current(path):
        seed.seed(path)  # first run, or a demo database from an older version
    app.teardown_appcontext(database.close_db)

    # ------------------------------------------------------------------ pages
    @app.get("/")
    def feed():
        mode = "naive" if request.args.get("rank") == "naive" else "trust"
        db = database.get_db()
        items = metrics.compute_all(db)
        key = "naive_score" if mode == "naive" else "trust_score"
        items.sort(key=lambda m: m[key], reverse=True)
        tapped = {r["reel_id"] for r in db.execute("SELECT reel_id FROM taps WHERE user_id = ?", (VIEWER_ID,))}
        following = {
            r["creator_id"]
            for r in db.execute("SELECT creator_id FROM follows WHERE user_id = ? AND ended_ts IS NULL", (VIEWER_ID,))
        }
        comments: dict[int, list] = {}
        for c in db.execute("SELECT * FROM comments ORDER BY id"):
            comments.setdefault(c["reel_id"], []).append(c)
        keywords = {m["id"]: _reel_keyword(m["handle"]) for m in items}
        return render_template(
            "feed.html", items=items, tapped=tapped, following=following, mode=mode, comments=comments, keywords=keywords
        )

    @app.get("/dms")
    def dms():
        mode = "naive" if request.args.get("rank") == "naive" else "trust"
        db = database.get_db()
        following = {
            r["creator_id"]
            for r in db.execute("SELECT creator_id FROM follows WHERE user_id = ? AND ended_ts IS NULL", (VIEWER_ID,))
        }
        keyword_rows = db.execute(
            """SELECT kd.id, kd.reel_id, kd.keyword, kd.ts, kd.unlocked, kd.last_reply, kd.bot_error,
                      r.product, r.link_url, r.paused, u.handle, u.id AS creator_id,
                      d.id AS dm_id, d.clicked_ts, d.reported_ts
               FROM keyword_dms kd
               JOIN reels r ON r.id = kd.reel_id
               JOIN users u ON u.id = r.creator_id
               LEFT JOIN dms d ON d.user_id = kd.user_id AND d.reel_id = kd.reel_id
               WHERE kd.user_id = ? ORDER BY kd.ts DESC""",
            (VIEWER_ID,),
        ).fetchall()
        kw_reels = {r["reel_id"] for r in keyword_rows}
        rows = db.execute(
            """SELECT d.id, d.ts, d.clicked_ts, d.reported_ts, r.id AS reel_id, r.product, r.link_url,
                      r.paused, u.handle, u.id AS creator_id
               FROM dms d JOIN reels r ON r.id = d.reel_id JOIN users u ON u.id = r.creator_id
               WHERE d.user_id = ? ORDER BY d.ts DESC""",
            (VIEWER_ID,),
        ).fetchall()
        rows = [r for r in rows if r["reel_id"] not in kw_reels]
        return render_template("dms.html", dms=rows, keyword_dms=keyword_rows, following=following, mode=mode)

    @app.get("/dashboard")
    def dashboard():
        mode = "naive" if request.args.get("rank") == "naive" else "trust"
        db = database.get_db()
        items = metrics.compute_all(db)
        naive_rank = {m["id"]: i for i, m in enumerate(sorted(items, key=lambda m: -m["naive_score"]), start=1)}
        trust_rank = {m["id"]: i for i, m in enumerate(sorted(items, key=lambda m: -m["trust_score"]), start=1)}
        totals = {
            "raw": sum(m["raw_taps"] for m in items),
            "valid": sum(m["valid_taps"] for m in items),
            "fake": sum(m["fake_total"] for m in items),
            "fake_kept": sum(m["fake_kept"] for m in items),
            "organic": sum(m["organic_total"] for m in items),
            "organic_dropped": sum(m["organic_dropped"] for m in items),
        }
        return render_template(
            "dashboard.html",
            items=sorted(items, key=lambda m: trust_rank[m["id"]]),
            naive_rank=naive_rank,
            trust_rank=trust_rank,
            totals=totals,
            r=ranking,
            mode=mode,
        )

    # -------------------------------------------------------------------- API
    @app.post("/api/reel/<int:reel_id>/tap")
    def tap(reel_id: int):
        db = database.get_db()
        reel = db.execute(
            "SELECT r.*, u.handle FROM reels r JOIN users u ON u.id = r.creator_id WHERE r.id = ?", (reel_id,)
        ).fetchone()
        if reel is None:
            return jsonify(error="not_found", message="Reel not found."), 404
        if not reel["button_enabled"]:
            return jsonify(error="not_available", message="This creator can't use the link button yet."), 403
        if reel["paused"]:
            return jsonify(error="paused", message="This button is paused while reports are reviewed."), 409

        if db.execute("SELECT 1 FROM taps WHERE user_id = ? AND reel_id = ?", (VIEWER_ID, reel_id)).fetchone():
            m = metrics.compute_reel(db, reel_id)
            return jsonify(ok=True, already=True, followed=False, public_count=m["public_count"],
                           message="You already requested this link. Check your DMs.")

        now = iso(now_utc())
        existing = db.execute(
            "SELECT id, ended_ts FROM follows WHERE user_id = ? AND creator_id = ?", (VIEWER_ID, reel["creator_id"])
        ).fetchone()
        following = existing is not None and existing["ended_ts"] is None

        db.execute(
            "INSERT INTO taps (user_id, reel_id, ts, was_following) VALUES (?,?,?,?)",
            (VIEWER_ID, reel_id, now, int(following)),
        )
        followed = False
        if reel["follow_gate"] and not following:
            if existing is None:
                db.execute(
                    "INSERT INTO follows (user_id, creator_id, ts, via_button, via_reel_id) VALUES (?,?,?,?,?)",
                    (VIEWER_ID, reel["creator_id"], now, 1, reel_id),
                )
            else:  # re-follow after an earlier unfollow
                db.execute(
                    "UPDATE follows SET ts = ?, ended_ts = NULL, via_button = 1, via_reel_id = ? WHERE id = ?",
                    (now, reel_id, existing["id"]),
                )
            followed = True
        db.execute("INSERT INTO dms (user_id, reel_id, ts) VALUES (?,?,?)", (VIEWER_ID, reel_id, now))
        db.commit()

        m = metrics.compute_reel(db, reel_id)
        msg = f"Link sent to your DMs. You now follow @{reel['handle']}." if followed else "Link sent to your DMs."
        return jsonify(ok=True, already=False, followed=followed, public_count=m["public_count"], message=msg)

    @app.post("/api/creator/<int:creator_id>/follow")
    def follow_creator(creator_id: int):
        db = database.get_db()
        now = iso(now_utc())
        existing = db.execute(
            "SELECT id, ended_ts FROM follows WHERE user_id = ? AND creator_id = ?", (VIEWER_ID, creator_id)
        ).fetchone()
        if existing is None:
            db.execute(
                "INSERT INTO follows (user_id, creator_id, ts, via_button, via_reel_id) VALUES (?,?,?,?,?)",
                (VIEWER_ID, creator_id, now, 0, None),
            )
        elif existing["ended_ts"] is not None:
            db.execute(
                "UPDATE follows SET ts = ?, ended_ts = NULL, via_button = 0, via_reel_id = NULL WHERE id = ?",
                (now, existing["id"]),
            )
        db.commit()
        return jsonify(ok=True, following=True)

    @app.post("/api/creator/<int:creator_id>/unfollow")
    def unfollow(creator_id: int):
        db = database.get_db()
        cur = db.execute(
            "UPDATE follows SET ended_ts = ? WHERE user_id = ? AND creator_id = ? AND ended_ts IS NULL",
            (iso(now_utc()), VIEWER_ID, creator_id),
        )
        db.commit()
        return jsonify(ok=True, changed=cur.rowcount > 0)

    @app.post("/api/reel/<int:reel_id>/comment")
    def post_comment(reel_id: int):
        db = database.get_db()
        reel = db.execute(
            "SELECT r.id, u.handle FROM reels r JOIN users u ON u.id = r.creator_id WHERE r.id = ?", (reel_id,)
        ).fetchone()
        if reel is None:
            return jsonify(error="not_found", message="Reel not found."), 404
        payload = request.get_json(silent=True) or {}
        body = (payload.get("body") or request.form.get("body") or "").strip()
        if not body:
            return jsonify(error="empty", message="Please enter a comment."), 400
        cur = db.execute(
            "INSERT INTO comments (reel_id, author, body, likes, is_creator) VALUES (?,?,?,?,?)",
            (reel_id, "you", body, 0, 0),
        )
        kw = _reel_keyword(reel["handle"])
        triggered = kw.lower() in body.lower() or "link" in body.lower()
        if triggered:
            now = iso(now_utc())
            existing = db.execute(
                "SELECT id FROM keyword_dms WHERE user_id = ? AND reel_id = ?", (VIEWER_ID, reel_id)
            ).fetchone()
            if existing is None:
                db.execute(
                    "INSERT INTO keyword_dms (user_id, reel_id, keyword, ts, unlocked) VALUES (?,?,?,?,0)",
                    (VIEWER_ID, reel_id, kw, now),
                )
            else:
                db.execute(
                    "UPDATE keyword_dms SET keyword = ?, ts = ? WHERE id = ?", (kw, now, existing["id"])
                )
        db.commit()
        count = db.execute("SELECT COUNT(*) FROM comments WHERE reel_id = ?", (reel_id,)).fetchone()[0]
        msg = f"Comment posted! Check your DMs from @{reel['handle']}." if triggered else "Comment posted."
        return jsonify(
            ok=True,
            comment={"id": cur.lastrowid, "author": "you", "body": body, "likes": 0, "is_creator": 0},
            comment_count=count,
            triggered_dm=triggered,
            keyword=kw,
            message=msg,
        )

    @app.post("/api/keyword_dm/<int:kd_id>/reply")
    def reply_keyword_dm(kd_id: int):
        db = database.get_db()
        kd = db.execute(
            """SELECT kd.*, r.product, r.link_url, r.paused, u.handle, u.id AS creator_id
               FROM keyword_dms kd
               JOIN reels r ON r.id = kd.reel_id
               JOIN users u ON u.id = r.creator_id
               WHERE kd.id = ? AND kd.user_id = ?""",
            (kd_id, VIEWER_ID),
        ).fetchone()
        if kd is None:
            return jsonify(error="not_found"), 404
        payload = request.get_json(silent=True) or {}
        text = (payload.get("text") or "").strip()
        if not text:
            return jsonify(error="empty", message="Please enter a reply."), 400

        is_following = db.execute(
            "SELECT 1 FROM follows WHERE user_id = ? AND creator_id = ? AND ended_ts IS NULL",
            (VIEWER_ID, kd["creator_id"]),
        ).fetchone() is not None

        if "yes" in text.lower():
            if not is_following:
                msg = f"Looks like you haven't followed @{kd['handle']} yet! Tap Follow above and reply YES."
                db.execute("UPDATE keyword_dms SET last_reply = ?, bot_error = ? WHERE id = ?", (text, msg, kd_id))
                db.commit()
                return jsonify(ok=True, unlocked=False, following=False, reply=text, bot_message=msg)

            now = iso(now_utc())
            db.execute("UPDATE keyword_dms SET unlocked = 1, last_reply = ?, bot_error = NULL WHERE id = ?", (text, kd_id))
            db.execute(
                "INSERT OR IGNORE INTO dms (user_id, reel_id, ts) VALUES (?,?,?)",
                (VIEWER_ID, kd["reel_id"], now),
            )
            db.commit()
            dm = db.execute(
                "SELECT id, clicked_ts, reported_ts FROM dms WHERE user_id = ? AND reel_id = ?",
                (VIEWER_ID, kd["reel_id"]),
            ).fetchone()
            return jsonify(
                ok=True,
                unlocked=True,
                following=True,
                reply=text,
                dm_id=dm["id"],
                product=kd["product"],
                link_url=kd["link_url"],
                paused=bool(kd["paused"]),
                clicked_ts=dm["clicked_ts"],
                reported_ts=dm["reported_ts"],
            )

        msg = f"Reply YES once you've followed @{kd['handle']} to unlock your link."
        db.execute("UPDATE keyword_dms SET last_reply = ?, bot_error = ? WHERE id = ?", (text, msg, kd_id))
        db.commit()
        return jsonify(ok=True, unlocked=False, following=is_following, reply=text, bot_message=msg)

    @app.post("/api/dm/<int:dm_id>/click")
    def click_link(dm_id: int):
        db = database.get_db()
        dm = db.execute(
            "SELECT d.id, d.clicked_ts, r.link_url FROM dms d JOIN reels r ON r.id = d.reel_id "
            "WHERE d.id = ? AND d.user_id = ?",
            (dm_id, VIEWER_ID),
        ).fetchone()
        if dm is None:
            return jsonify(error="not_found"), 404
        if dm["clicked_ts"] is None:
            db.execute("UPDATE dms SET clicked_ts = ? WHERE id = ?", (iso(now_utc()), dm_id))
            db.commit()
        return jsonify(ok=True, url=dm["link_url"])

    @app.post("/api/dm/<int:dm_id>/report")
    def report_link(dm_id: int):
        db = database.get_db()
        dm = db.execute("SELECT id, reel_id, reported_ts FROM dms WHERE id = ? AND user_id = ?",
                        (dm_id, VIEWER_ID)).fetchone()
        if dm is None:
            return jsonify(error="not_found"), 404
        if dm["reported_ts"] is None:
            db.execute("UPDATE dms SET reported_ts = ? WHERE id = ?", (iso(now_utc()), dm_id))
            db.commit()
        m = metrics.compute_reel(db, dm["reel_id"])
        paused = ranking.should_pause(m["reports"], m["dms"])
        if paused and not m["paused"]:
            db.execute("UPDATE reels SET paused = 1 WHERE id = ?", (dm["reel_id"],))
            db.commit()
        return jsonify(ok=True, reports=m["reports"], paused=paused)

    @app.post("/api/reset")
    def reset():
        database.close_db()
        seed.seed(app.config["DB_PATH"])
        return jsonify(ok=True)

    return app


if __name__ == "__main__":
    create_app().run(port=int(os.environ.get("PORT", 5000)), debug=False)
