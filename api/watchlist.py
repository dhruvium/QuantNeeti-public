"""
Watchlist API Blueprint.

Groups (tabs) and symbols CRUD for the Watchlist screen.
Persists per-user data and maps Yahoo Finance symbols to TradingView format.
"""

from __future__ import annotations


from flask import Blueprint, jsonify, request, session

from core.utils import bad_request, db_connection, login_required_json
from core.time_utils import utc_now_iso_with_offset
from config.pricing_config import PLAN_LIMITS

watchlist_bp = Blueprint("watchlist_bp", __name__, url_prefix="/api/watchlist")

# Yahoo Finance exchange display names / codes → TradingView exchange prefix
_TV_EXCHANGE_MAP = {
    "NASDAQ": "NASDAQ",
    "NMS": "NASDAQ",
    "NCM": "NASDAQ",
    "NGM": "NASDAQ",
    "NYSE": "NYSE",
    "NYQ": "NYSE",
    "AMEX": "AMEX",
    "ASE": "AMEX",
    "ARCA": "AMEX",
    "PCX": "AMEX",
    "BATS": "BATS",
    "BTS": "BATS",
    "OTC": "OTC",
    "PNK": "OTC",
    "OEM": "OTC",
    "NSE": "NSE",
    "NSI": "NSE",
    "BSE": "BSE",
    "BOM": "BSE",
    "LSE": "LSE",
    "LON": "LSE",
    "LONDON": "LSE",
    "XETRA": "XETR",
    "GER": "XETR",
    "FRA": "FWB",
    "FRANKFURT": "FWB",
    "EURONEXT PARIS": "EURONEXT",
    "PARIS": "EURONEXT",
    "EPA": "EURONEXT",
    "PAR": "EURONEXT",
    "AMSTERDAM": "EURONEXT",
    "AMS": "EURONEXT",
    "EURONEXT AMSTERDAM": "EURONEXT",
    "BRUSSELS": "EURONEXT",
    "EBR": "EURONEXT",
    "LISBON": "EURONEXT",
    "ELI": "EURONEXT",
    "MIL": "MIL",
    "BORSA ITALIANA": "MIL",
    "MILAN": "MIL",
    "BME": "BME",
    "MADRID": "BME",
    "MCE": "BME",
    "SIX": "SIX",
    "SWX": "SIX",
    "SWISS": "SIX",
    "VIE": "VIE",
    "VIENNA": "VIE",
    "STO": "OMXSTO",
    "STOCKHOLM": "OMXSTO",
    "HEL": "OMXHEX",
    "HELSINKI": "OMXHEX",
    "CPH": "OMXCOP",
    "COPENHAGEN": "OMXCOP",
    "OSL": "OSL",
    "OSLO": "OSL",
    "HKEX": "HKEX",
    "HKG": "HKEX",
    "HONG KONG": "HKEX",
    "TSE": "TSE",
    "TYO": "TSE",
    "TOKYO": "TSE",
    "TSE TOKYO": "TSE",
    "JPX": "TSE",
    "SSE": "SSE",
    "SHANGHAI": "SSE",
    "SHH": "SSE",
    "SZSE": "SZSE",
    "SHENZHEN": "SZSE",
    "SHZ": "SZSE",
    "SGX": "SGX",
    "SINGAPORE": "SGX",
    "SES": "SGX",
    "ASX": "ASX",
    "AUSTRALIA": "ASX",
    "KRX": "KRX",
    "KOSPI": "KRX",
    "KSC": "KRX",
    "KOSDAQ": "KOSDAQ",
    "KOE": "KOSDAQ",
    "TWSE": "TWSE",
    "TAIWAN": "TWSE",
    "TAI": "TWSE",
    "TPE": "TWSE",
    "TSX": "TSX",
    "TORONTO": "TSX",
    "TOR": "TSX",
    "TSXV": "TSXV",
    "B3": "BMFBOVESPA",
    "SAO": "BMFBOVESPA",
    "SAO PAULO": "BMFBOVESPA",
    "BVMF": "BMFBOVESPA",
    "JSE": "JSE",
    "JOHANNESBURG": "JSE",
    "TASE": "TASE",
    "TEL AVIV": "TASE",
    "TLV": "TASE",
    "CRYPTO": "BINANCE",
    "CCC": "BINANCE",
    "CCY": "FX_IDC",
    "FOREX": "FX_IDC",
}

# Yahoo suffix → TradingView exchange (when exchange string is ambiguous)
_SUFFIX_TV_MAP = {
    "NS": "NSE",
    "BO": "BSE",
    "L": "LSE",
    "DE": "XETR",
    "F": "FWB",
    "PA": "EURONEXT",
    "AS": "EURONEXT",
    "BR": "EURONEXT",
    "LS": "EURONEXT",
    "MI": "MIL",
    "MC": "BME",
    "SW": "SIX",
    "VI": "VIE",
    "ST": "OMXSTO",
    "HE": "OMXHEX",
    "CO": "OMXCOP",
    "OL": "OSL",
    "HK": "HKEX",
    "T": "TSE",
    "SS": "SSE",
    "SZ": "SZSE",
    "SI": "SGX",
    "AX": "ASX",
    "KS": "KRX",
    "KQ": "KOSDAQ",
    "TW": "TWSE",
    "TO": "TSX",
    "V": "TSXV",
    "SA": "BMFBOVESPA",
    "JO": "JSE",
    "TA": "TASE",
    "MX": "BMV",
}


def init_watchlist_tables(conn) -> None:
    """Create watchlist_groups and watchlist_items tables."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS watchlist_groups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL DEFAULT 'My Watchlist',
            sort_order INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS watchlist_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            group_id INTEGER NOT NULL,
            symbol TEXT NOT NULL,
            tv_symbol TEXT NOT NULL,
            display_name TEXT NOT NULL,
            notes TEXT NOT NULL DEFAULT '',
            sort_order INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE,
            FOREIGN KEY(group_id) REFERENCES watchlist_groups(id) ON DELETE CASCADE,
            UNIQUE(user_id, group_id, symbol)
        );

        CREATE INDEX IF NOT EXISTS idx_watchlist_groups_user
            ON watchlist_groups(user_id, sort_order);
        CREATE INDEX IF NOT EXISTS idx_watchlist_items_user
            ON watchlist_items(user_id, group_id, sort_order);
        """
    )
    conn.commit()


def _group_to_dict(row, items=None) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "sort_order": row["sort_order"],
        "created_at": row["created_at"],
        "items": items if items is not None else [],
    }


def _item_to_dict(row) -> dict:
    return {
        "id": row["id"],
        "group_id": row["group_id"],
        "symbol": row["symbol"],
        "tv_symbol": row["tv_symbol"],
        "display_name": row["display_name"],
        "notes": row["notes"] or "",
        "sort_order": row["sort_order"],
        "created_at": row["created_at"],
    }


def to_tv_symbol(symbol: str, exchange: str = "") -> str:
    """Convert Yahoo Finance symbol + exchange to TradingView EXCHANGE:TICKER."""
    symbol = (symbol or "").strip().upper()
    if not symbol:
        return ""

    # Already in TV format
    if ":" in symbol:
        return symbol

    ticker = symbol
    tv_ex = ""

    if "." in symbol:
        base, suffix = symbol.rsplit(".", 1)
        ticker = base
        tv_ex = _SUFFIX_TV_MAP.get(suffix.upper(), "")

    if not tv_ex and exchange:
        key = exchange.strip().upper()
        tv_ex = _TV_EXCHANGE_MAP.get(key, "")
        if not tv_ex:
            # Try partial / normalised match
            compact = " ".join(key.replace("_", " ").split())
            tv_ex = _TV_EXCHANGE_MAP.get(compact, "")
            if not tv_ex:
                for map_key, map_val in _TV_EXCHANGE_MAP.items():
                    if map_key in compact or compact in map_key:
                        tv_ex = map_val
                        break

    if not tv_ex:
        # US equities without suffix default to NASDAQ-style bare ticker on TV
        # Prefer NASDAQ; TV resolves many dual-listed names either way
        tv_ex = "NASDAQ"

    # HK tickers often need leading zeros stripped for TV (0700 → 700)
    if tv_ex == "HKEX" and ticker.isdigit():
        ticker = str(int(ticker))

    return f"{tv_ex}:{ticker}"


def _user_plan(conn, user_id: int) -> str:
    row = conn.execute(
        "SELECT plan FROM subscriptions WHERE user_id = ?", (user_id,)
    ).fetchone()
    return (row["plan"] if row and row["plan"] else "free").lower()


def _symbol_limit(plan: str) -> int:
    tier = (plan or "free").lower()
    limits = PLAN_LIMITS.get(tier) or PLAN_LIMITS["free"]
    return int(limits.get("watchlist_symbols", PLAN_LIMITS["free"]["watchlist_symbols"]))


def _count_user_symbols(conn, user_id: int) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS cnt FROM watchlist_items WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    return int(row["cnt"] if row else 0)


def _ensure_default_group(conn, user_id: int) -> int:
    """Ensure user has at least one group; return its id."""
    row = conn.execute(
        "SELECT id FROM watchlist_groups WHERE user_id = ? ORDER BY sort_order ASC, id ASC LIMIT 1",
        (user_id,),
    ).fetchone()
    if row:
        return int(row["id"])
    cur = conn.execute(
        "INSERT INTO watchlist_groups (user_id, name, sort_order, created_at) VALUES (?, ?, 0, ?)",
        (user_id, "My Watchlist", utc_now_iso_with_offset()),
    )
    conn.commit()
    return int(cur.lastrowid)


def _get_user_group(conn, user_id: int, group_id: int):
    return conn.execute(
        "SELECT * FROM watchlist_groups WHERE id = ? AND user_id = ?",
        (group_id, user_id),
    ).fetchone()


def _get_user_item(conn, user_id: int, item_id: int):
    return conn.execute(
        "SELECT * FROM watchlist_items WHERE id = ? AND user_id = ?",
        (item_id, user_id),
    ).fetchone()


def _load_groups_tree(conn, user_id: int) -> list[dict]:
    groups = conn.execute(
        "SELECT * FROM watchlist_groups WHERE user_id = ? ORDER BY sort_order ASC, id ASC",
        (user_id,),
    ).fetchall()
    if not groups:
        _ensure_default_group(conn, user_id)
        groups = conn.execute(
            "SELECT * FROM watchlist_groups WHERE user_id = ? ORDER BY sort_order ASC, id ASC",
            (user_id,),
        ).fetchall()

    items = conn.execute(
        "SELECT * FROM watchlist_items WHERE user_id = ? ORDER BY sort_order ASC, id ASC",
        (user_id,),
    ).fetchall()
    by_group: dict[int, list] = {}
    for it in items:
        by_group.setdefault(int(it["group_id"]), []).append(_item_to_dict(it))

    return [_group_to_dict(g, by_group.get(int(g["id"]), [])) for g in groups]


# Groups


@watchlist_bp.get("/groups")
@login_required_json
def list_groups():
    user_id = session["user_id"]
    with db_connection() as conn:
        groups = _load_groups_tree(conn, user_id)
        plan = _user_plan(conn, user_id)
        used = _count_user_symbols(conn, user_id)
        limit = _symbol_limit(plan)
    return jsonify({
        "groups": groups,
        "limits": {"used": used, "max": limit, "plan": plan},
    })


@watchlist_bp.post("/groups")
@login_required_json
def create_group():
    user_id = session["user_id"]
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return bad_request("Group name is required.")
    if len(name) > 64:
        return bad_request("Group name must be 64 characters or fewer.")

    with db_connection() as conn:
        max_order = conn.execute(
            "SELECT COALESCE(MAX(sort_order), -1) AS m FROM watchlist_groups WHERE user_id = ?",
            (user_id,),
        ).fetchone()["m"]
        cur = conn.execute(
            "INSERT INTO watchlist_groups (user_id, name, sort_order, created_at) VALUES (?, ?, ?, ?)",
            (user_id, name, int(max_order) + 1, utc_now_iso_with_offset()),
        )
        conn.commit()
        group_id = int(cur.lastrowid)
        row = conn.execute("SELECT * FROM watchlist_groups WHERE id = ?", (group_id,)).fetchone()
    return jsonify({"group": _group_to_dict(row, [])}), 201


@watchlist_bp.put("/groups/<int:group_id>")
@login_required_json
def update_group(group_id: int):
    user_id = session["user_id"]
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return bad_request("Group name is required.")
    if len(name) > 64:
        return bad_request("Group name must be 64 characters or fewer.")

    with db_connection() as conn:
        row = _get_user_group(conn, user_id, group_id)
        if not row:
            return bad_request("Group not found.", 404)
        conn.execute(
            "UPDATE watchlist_groups SET name = ? WHERE id = ? AND user_id = ?",
            (name, group_id, user_id),
        )
        conn.commit()
        row = _get_user_group(conn, user_id, group_id)
        items = [
            _item_to_dict(r)
            for r in conn.execute(
                "SELECT * FROM watchlist_items WHERE group_id = ? AND user_id = ? ORDER BY sort_order ASC, id ASC",
                (group_id, user_id),
            ).fetchall()
        ]
    return jsonify({"group": _group_to_dict(row, items)})


@watchlist_bp.delete("/groups/<int:group_id>")
@login_required_json
def delete_group(group_id: int):
    user_id = session["user_id"]
    with db_connection() as conn:
        row = _get_user_group(conn, user_id, group_id)
        if not row:
            return bad_request("Group not found.", 404)
        count = conn.execute(
            "SELECT COUNT(*) AS cnt FROM watchlist_groups WHERE user_id = ?",
            (user_id,),
        ).fetchone()["cnt"]
        if int(count) <= 1:
            return bad_request("Cannot delete the last group. Rename it instead.")
        conn.execute(
            "DELETE FROM watchlist_items WHERE group_id = ? AND user_id = ?",
            (group_id, user_id),
        )
        conn.execute(
            "DELETE FROM watchlist_groups WHERE id = ? AND user_id = ?",
            (group_id, user_id),
        )
        conn.commit()
    return jsonify({"deleted": True, "id": group_id})


# Items


@watchlist_bp.post("/items")
@login_required_json
def add_item():
    user_id = session["user_id"]
    data = request.get_json(silent=True) or {}
    symbol = (data.get("symbol") or "").strip().upper()
    display_name = (data.get("display_name") or data.get("name") or symbol).strip()
    exchange = (data.get("exchange") or "").strip()
    notes = (data.get("notes") or "").strip()
    tv_symbol = (data.get("tv_symbol") or "").strip().upper()
    group_id = data.get("group_id")

    if not symbol:
        return bad_request("Symbol is required.")
    if len(symbol) > 32:
        return bad_request("Symbol is too long.")
    if len(display_name) > 128:
        display_name = display_name[:128]
    if len(notes) > 1000:
        return bad_request("Notes must be 1000 characters or fewer.")

    if not tv_symbol:
        tv_symbol = to_tv_symbol(symbol, exchange)

    with db_connection() as conn:
        plan = _user_plan(conn, user_id)
        limit = _symbol_limit(plan)
        used = _count_user_symbols(conn, user_id)
        if used >= limit:
            msg = f"Watchlist limit reached ({used}/{limit}). Remove a symbol to add another."
            return jsonify({
                "blocked": True,
                "fair_use_limit": True,
                "plan": plan,
                "key": "watchlist_symbols",
                "used": used,
                "max": limit,
                "error": msg,
                "message": msg,
            }), 429

        if group_id is None:
            group_id = _ensure_default_group(conn, user_id)
        else:
            try:
                group_id = int(group_id)
            except (TypeError, ValueError):
                return bad_request("Invalid group_id.")
            if not _get_user_group(conn, user_id, group_id):
                return bad_request("Group not found.", 404)

        existing = conn.execute(
            "SELECT id FROM watchlist_items WHERE user_id = ? AND group_id = ? AND symbol = ?",
            (user_id, group_id, symbol),
        ).fetchone()
        if existing:
            return bad_request("Symbol already exists in this group.")

        max_order = conn.execute(
            "SELECT COALESCE(MAX(sort_order), -1) AS m FROM watchlist_items WHERE group_id = ?",
            (group_id,),
        ).fetchone()["m"]
        cur = conn.execute(
            """
            INSERT INTO watchlist_items
                (user_id, group_id, symbol, tv_symbol, display_name, notes, sort_order, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (user_id, group_id, symbol, tv_symbol, display_name, notes, int(max_order) + 1, utc_now_iso_with_offset()),
        )
        conn.commit()
        item_id = int(cur.lastrowid)
        row = conn.execute("SELECT * FROM watchlist_items WHERE id = ?", (item_id,)).fetchone()
        used = _count_user_symbols(conn, user_id)
    return jsonify({
        "item": _item_to_dict(row),
        "limits": {"used": used, "max": limit, "plan": plan},
    }), 201


@watchlist_bp.put("/items/<int:item_id>")
@login_required_json
def update_item(item_id: int):
    user_id = session["user_id"]
    data = request.get_json(silent=True) or {}

    with db_connection() as conn:
        row = _get_user_item(conn, user_id, item_id)
        if not row:
            return bad_request("Item not found.", 404)

        notes = row["notes"] or ""
        group_id = int(row["group_id"])
        display_name = row["display_name"]

        if "notes" in data:
            notes = (data.get("notes") or "").strip()
            if len(notes) > 1000:
                return bad_request("Notes must be 1000 characters or fewer.")

        if "display_name" in data and data.get("display_name") is not None:
            display_name = str(data.get("display_name") or "").strip() or display_name
            if len(display_name) > 128:
                display_name = display_name[:128]

        if "group_id" in data and data.get("group_id") is not None:
            try:
                new_gid = int(data["group_id"])
            except (TypeError, ValueError):
                return bad_request("Invalid group_id.")
            if new_gid != group_id:
                if not _get_user_group(conn, user_id, new_gid):
                    return bad_request("Target group not found.", 404)
                clash = conn.execute(
                    "SELECT id FROM watchlist_items WHERE user_id = ? AND group_id = ? AND symbol = ? AND id != ?",
                    (user_id, new_gid, row["symbol"], item_id),
                ).fetchone()
                if clash:
                    return bad_request("Symbol already exists in the target group.")
                group_id = new_gid

        conn.execute(
            """
            UPDATE watchlist_items
            SET notes = ?, group_id = ?, display_name = ?
            WHERE id = ? AND user_id = ?
            """,
            (notes, group_id, display_name, item_id, user_id),
        )
        conn.commit()
        row = _get_user_item(conn, user_id, item_id)
    return jsonify({"item": _item_to_dict(row)})


@watchlist_bp.delete("/items/<int:item_id>")
@login_required_json
def delete_item(item_id: int):
    user_id = session["user_id"]
    with db_connection() as conn:
        row = _get_user_item(conn, user_id, item_id)
        if not row:
            return bad_request("Item not found.", 404)
        conn.execute(
            "DELETE FROM watchlist_items WHERE id = ? AND user_id = ?",
            (item_id, user_id),
        )
        conn.commit()
        plan = _user_plan(conn, user_id)
        used = _count_user_symbols(conn, user_id)
        limit = _symbol_limit(plan)
    return jsonify({
        "deleted": True,
        "id": item_id,
        "limits": {"used": used, "max": limit, "plan": plan},
    })


@watchlist_bp.post("/reorder")
@login_required_json
def reorder():
    """Bulk update sort orders for groups and/or items.

    Body:
      {
        "groups": [{"id": 1, "sort_order": 0}, ...],
        "items":  [{"id": 5, "sort_order": 0, "group_id": 1}, ...]
      }
    """
    user_id = session["user_id"]
    data = request.get_json(silent=True) or {}
    groups = data.get("groups") or []
    items = data.get("items") or []

    if not isinstance(groups, list) or not isinstance(items, list):
        return bad_request("groups and items must be arrays.")

    with db_connection() as conn:
        for g in groups:
            try:
                gid = int(g["id"])
                order = int(g["sort_order"])
            except (KeyError, TypeError, ValueError):
                return bad_request("Invalid group reorder entry.")
            conn.execute(
                "UPDATE watchlist_groups SET sort_order = ? WHERE id = ? AND user_id = ?",
                (order, gid, user_id),
            )

        for it in items:
            try:
                iid = int(it["id"])
                order = int(it["sort_order"])
            except (KeyError, TypeError, ValueError):
                return bad_request("Invalid item reorder entry.")
            if "group_id" in it and it["group_id"] is not None:
                try:
                    gid = int(it["group_id"])
                except (TypeError, ValueError):
                    return bad_request("Invalid item group_id.")
                if not _get_user_group(conn, user_id, gid):
                    return bad_request("Group not found.", 404)
                conn.execute(
                    "UPDATE watchlist_items SET sort_order = ?, group_id = ? WHERE id = ? AND user_id = ?",
                    (order, gid, iid, user_id),
                )
            else:
                conn.execute(
                    "UPDATE watchlist_items SET sort_order = ? WHERE id = ? AND user_id = ?",
                    (order, iid, user_id),
                )
        conn.commit()
        tree = _load_groups_tree(conn, user_id)
    return jsonify({"groups": tree, "reordered": True})
