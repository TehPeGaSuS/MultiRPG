"""db/database.py — All SQL lives here."""
import hashlib, hmac, os, random, time
from pathlib import Path
from typing import Optional
import aiosqlite

SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"
ITEM_SLOTS  = [
    "trinket","amulet","idol","cutlass","tricorn",
    "coat","gauntlets","buckler","breeches","sea boots",
]

class Database:
    def __init__(self, path: Path):
        self.path  = path
        self._conn: Optional[aiosqlite.Connection] = None

    async def connect(self):
        self._conn = await aiosqlite.connect(self.path)
        self._conn.row_factory = lambda cur, row: dict(zip([c[0] for c in cur.description], row))
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.execute("PRAGMA foreign_keys=ON")
        await self._conn.executescript(SCHEMA_PATH.read_text())
        await self.ensure_item_rows()
        await self._conn.commit()

    async def ensure_item_rows(self):
        """Every player must own one row per slot (set_item/steal_item only
        UPDATE). Backfill any that are missing, e.g. after an old reset that
        deleted the rows."""
        await self._conn.executemany(
            "INSERT OR IGNORE INTO items(player_id,slot,level) "
            "SELECT id, ?, 0 FROM players",
            [(slot,) for slot in ITEM_SLOTS])

    async def close(self):
        if self._conn: await self._conn.close()

    @property
    def conn(self): return self._conn

    @staticmethod
    def hash_password(pw: str) -> str:
        """Salted scrypt, stored as 'scrypt$<salt hex>$<hash hex>'."""
        salt = os.urandom(16)
        dk = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1)
        return f"scrypt${salt.hex()}${dk.hex()}"

    @staticmethod
    def verify_password(pw: str, stored: str) -> bool:
        if stored.startswith("scrypt$"):
            _, salt, digest = stored.split("$")
            dk = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1)
            return hmac.compare_digest(dk.hex(), digest)
        # Legacy unsalted SHA-256 hash (upgraded on next successful login)
        legacy = hashlib.sha256(pw.encode()).hexdigest()  # lgtm[py/weak-sensitive-data-hashing]
        return hmac.compare_digest(legacy, stored)

    @staticmethod
    def needs_rehash(stored: str) -> bool:
        return not stored.startswith("scrypt$")

    # ── Players ───────────────────────────────────────────────────────────────

    async def register_player(self, username, network, password,
                               char_class="Adventurer", alignment="n") -> Optional[int]:
        pos_x, pos_y = random.randint(0,499), random.randint(0,499)
        try:
            async with self.conn.execute(
                "INSERT INTO players(username,network,password_hash,class,alignment,pos_x,pos_y,ttl,next_ttl)"
                " VALUES(?,?,?,?,?,?,?,600,600)",
                (username,network,self.hash_password(password),char_class,alignment,pos_x,pos_y)
            ) as cur:
                pid = cur.lastrowid
            for slot in ITEM_SLOTS:
                await self.conn.execute(
                    "INSERT INTO items(player_id,slot,level) VALUES(?,?,0)", (pid,slot))
            await self.conn.commit()
            return pid
        except aiosqlite.IntegrityError:
            return None

    async def get_player(self, username, network):
        async with self.conn.execute(
            "SELECT * FROM players WHERE username=? AND network=?", (username,network)
        ) as c: return await c.fetchone()

    async def get_player_by_id(self, pid):
        async with self.conn.execute("SELECT * FROM players WHERE id=?", (pid,)) as c:
            return await c.fetchone()

    # ── Game state & Hall of Fame ────────────────────────────────────────────────

    async def get_round(self) -> int:
        try:
            async with self.conn.execute("SELECT round FROM game_state WHERE id=1") as c:
                row = await c.fetchone()
            return row["round"] if row else 1
        except Exception:
            return 1  # table doesn't exist yet — schema not applied

    async def record_hof(self, round_num: int, rank: int, p: dict, item_sum: int):
        await self.conn.execute(
            "INSERT INTO hall_of_fame (round,rank,username,class,network,level,item_sum) "
            "VALUES (?,?,?,?,?,?,?)",
            (round_num, rank, p["username"], p["class"],
             p["network"], p["level"], item_sum))
        await self.conn.commit()

    async def get_hof(self) -> list:
        async with self.conn.execute(
            "SELECT * FROM hall_of_fame ORDER BY round DESC, rank ASC") as c:
            return await c.fetchall()

    async def reset_round(self):
        """Reset all player stats for a new round. Preserve username, password,
        network, is_admin, last_login (it is a real login time, used by
        DELOLD). Wipe level, TTL, items, penalties, position.
        Login session (is_online, current_nick, online_since, userhost, channel)
        is preserved so players stay logged in across the reset and keep idling."""
        now = int(__import__('time').time())
        # Scatter players to random grid positions (0..499, matching MAP_X/MAP_Y
        # and new-player placement). abs(random())%500 evaluates per-row, so each
        # player lands on a different tile — otherwise everyone stacks on (0,0)
        # and the collision-battle logic fires a fight every tick.
        await self.conn.execute("""
            UPDATE players SET
                level=0, ttl=600, next_ttl=600,
                pos_x=abs(random())%500, pos_y=abs(random())%500, alignment='n',
                pen_mesg=0, pen_nick=0, pen_part=0,
                pen_kick=0, pen_quit=0, pen_quest=0, pen_logout=0,
                idled=0
            """)
        # Zero the rows rather than deleting them: set_item/steal_item only
        # UPDATE, so a player without rows could never hold an item again.
        await self.conn.execute("UPDATE items SET level=0, name=NULL, is_unique=0")
        await self.conn.execute("UPDATE game_state SET round=round+1, reset_at=? WHERE id=1", (now,))
        await self.conn.commit()

    # ── Quest persistence ─────────────────────────────────────────────────────

    async def save_quest(self, quest: dict):
        """Persist current quest state to DB singleton row."""
        questers = quest.get("questers", [])
        ids = [q["id"] for q in questers] + [None] * 4
        p1 = quest.get("p1") or (None, None)
        p2 = quest.get("p2") or (None, None)
        await self.conn.execute("""
            UPDATE quest SET
                active=?, quest_type=?, stage=?, text=?, qtime=?,
                p1x=?, p1y=?, p1name=?, p2x=?, p2y=?, p2name=?,
                quester1_id=?, quester2_id=?, quester3_id=?, quester4_id=?
            WHERE id=1""", (
            1 if questers else 0,
            quest.get("type", 1), quest.get("stage", 1),
            quest.get("text", ""), int(quest.get("qtime", 0)),
            p1[0], p1[1], quest.get("p1name", ""),
            p2[0], p2[1], quest.get("p2name", ""),
            ids[0], ids[1], ids[2], ids[3],
        ))
        await self.conn.commit()

    async def load_quest(self) -> dict:
        """Load quest state from DB. Returns empty quest dict if none active."""
        empty = {"questers": [], "type": 1, "stage": 1,
                 "p1": None, "p2": None, "qtime": 0, "text": "",
                 "p1name": "", "p2name": ""}
        async with self.conn.execute("SELECT * FROM quest WHERE id=1") as c:
            row = await c.fetchone()
        if not row or not row["active"]:
            return empty
        # Load questers
        qids = [row["quester1_id"], row["quester2_id"],
                row["quester3_id"], row["quester4_id"]]
        questers = []
        for qid in qids:
            if qid:
                p = await self.get_player_by_id(qid)
                if p:
                    questers.append(dict(p))
        if not questers:
            return empty
        p1 = (row["p1x"], row["p1y"]) if row["p1x"] is not None else None
        p2 = (row["p2x"], row["p2y"]) if row["p2x"] is not None else None
        return {
            "questers": questers,
            "type":     row["quest_type"],
            "stage":    row["stage"],
            "text":     row["text"],
            "qtime":    row["qtime"],
            "p1":       p1,
            "p2":       p2,
            "p1name":   row["p1name"] or "",
            "p2name":   row["p2name"] or "",
        }

    async def clear_quest(self):
        """Mark quest as inactive in DB."""
        await self.conn.execute(
            "UPDATE quest SET active=0, quester1_id=NULL, quester2_id=NULL,"
            " quester3_id=NULL, quester4_id=NULL WHERE id=1")
        await self.conn.commit()

    async def get_player_by_userhost(self, userhost, network):
        """Find an offline player whose stored userhost matches — for auto-login on JOIN."""
        async with self.conn.execute(
            "SELECT * FROM players WHERE userhost=? AND network=? AND is_online=0"
            " ORDER BY last_login DESC LIMIT 1",
            (userhost, network)) as c:
            return await c.fetchone()

    async def get_players_by_host(self, host, network):
        """Every player, online or not, whose stored userhost has this user@host."""
        async with self.conn.execute(
            "SELECT * FROM players WHERE network=? AND instr(userhost,'!')>0"
            " AND substr(userhost,instr(userhost,'!')+1)=?", (network, host)) as c:
            return await c.fetchall()

    async def get_player_by_nick(self, nick, network):
        async with self.conn.execute(
            "SELECT * FROM players WHERE current_nick=? AND network=?"
            " ORDER BY is_online DESC LIMIT 1", (nick,network)
        ) as c: return await c.fetchone()

    async def get_online_players(self):
        async with self.conn.execute("SELECT * FROM players WHERE is_online=1") as c:
            return await c.fetchall()

    async def get_all_players(self):
        async with self.conn.execute(
            "SELECT * FROM players ORDER BY level DESC, ttl ASC") as c:
            return await c.fetchall()

    async def set_online(self, pid, nick, channel, userhost=""):
        now = int(time.time())
        await self.conn.execute(
            "UPDATE players SET is_online=1,current_nick=?,channel=?,online_since=?,last_login=?,userhost=? WHERE id=?",
            (nick,channel,now,now,userhost,pid))
        await self.conn.commit()

    async def set_offline(self, pid):
        await self.conn.execute(
            "UPDATE players SET is_online=0,current_nick=NULL WHERE id=?", (pid,))
        await self.conn.commit()

    async def get_previously_online(self, network):
        async with self.conn.execute(
            "SELECT * FROM players WHERE network=? AND is_online=1",
            (network,)
        ) as c: return await c.fetchall()

    async def update_nick(self, pid, nick):
        await self.conn.execute("UPDATE players SET current_nick=? WHERE id=?", (nick,pid))
        await self.conn.commit()

    async def update_userhost(self, pid, userhost):
        await self.conn.execute("UPDATE players SET userhost=? WHERE id=?", (userhost,pid))
        await self.conn.commit()

    async def update_position(self, pid, x, y):
        await self.conn.execute("UPDATE players SET pos_x=?,pos_y=? WHERE id=?", (x,y,pid))

    async def reduce_ttl(self, pid, seconds):
        """Take seconds off the clock (never below 0). Relative on purpose: writing
        back a TTL read earlier would undo whatever changed it in between."""
        await self.conn.execute(
            "UPDATE players SET ttl=MAX(0,ttl-?) WHERE id=?", (seconds,pid))

    async def add_penalty(self, pid, seconds, col=None):
        """Add seconds to TTL. If col is given (e.g. 'pen_mesg'), also update that counter."""
        if col and col in ("pen_mesg","pen_nick","pen_part","pen_kick",
                           "pen_quit","pen_quest","pen_logout"):
            await self.conn.execute(
                f"UPDATE players SET ttl=ttl+?, {col}={col}+? WHERE id=?",
                (max(0,seconds), max(0,seconds), pid))
        else:
            await self.conn.execute(
                "UPDATE players SET ttl=ttl+? WHERE id=?", (max(0,seconds),pid))
        await self.conn.commit()

    async def level_up(self, pid, new_level, new_ttl):
        await self.conn.execute(
            "UPDATE players SET level=?,ttl=?,next_ttl=? WHERE id=?",
            (new_level,new_ttl,new_ttl,pid))
        await self.conn.commit()

    # ── Items ─────────────────────────────────────────────────────────────────

    async def get_items(self, pid):
        async with self.conn.execute(
            "SELECT * FROM items WHERE player_id=? ORDER BY slot", (pid,)) as c:
            return await c.fetchall()

    async def get_item_sum(self, pid) -> int:
        async with self.conn.execute(
            "SELECT COALESCE(SUM(level),0) as t FROM items WHERE player_id=?", (pid,)) as c:
            row = await c.fetchone()
            return row["t"] if row else 0

    async def get_highest_item_sum(self) -> int:
        async with self.conn.execute(
            "SELECT COALESCE(MAX(s.t),0) as m FROM (SELECT SUM(level) as t FROM items GROUP BY player_id) s"
        ) as c:
            row = await c.fetchone()
            return row["m"] if row else 0

    async def set_item(self, pid, slot, level, name=None, is_unique=False):
        await self.conn.execute(
            "UPDATE items SET level=?,name=?,is_unique=? WHERE player_id=? AND slot=?",
            (level,name,int(is_unique),pid,slot))
        await self.conn.commit()

    async def steal_item(self, winner_id, loser_id):
        w = {r["slot"]:r for r in await self.get_items(winner_id)}
        l = {r["slot"]:r for r in await self.get_items(loser_id)}
        # original: pick a random slot first; no swap unless the loser's is better
        slot  = random.choice(ITEM_SLOTS)
        if l[slot]["level"] <= w[slot]["level"]: return None
        w_lvl = w[slot]["level"]
        l_lvl = l[slot]["level"]
        await self.conn.execute(
            "UPDATE items SET level=?,name=NULL,is_unique=0 WHERE player_id=? AND slot=?",
            (l_lvl,winner_id,slot))
        await self.conn.execute(
            "UPDATE items SET level=?,name=NULL,is_unique=0 WHERE player_id=? AND slot=?",
            (w_lvl,loser_id,slot))
        await self.conn.commit()
        return slot, l_lvl, w_lvl

    async def modify_item_level(self, pid, slot, delta_pct):
        async with self.conn.execute(
            "SELECT level FROM items WHERE player_id=? AND slot=?", (pid,slot)) as c:
            row = await c.fetchone()
        if not row or row["level"] == 0: return
        await self.conn.execute(
            "UPDATE items SET level=? WHERE player_id=? AND slot=?",
            (max(0, round(row["level"]*(1+delta_pct))), pid, slot))
        await self.conn.commit()

    # ── Events ────────────────────────────────────────────────────────────────

    async def log_event(self, event_type, message, p1=None, p2=None):
        await self.conn.execute(
            "INSERT INTO events(event_type,message,player1_id,player2_id) VALUES(?,?,?,?)",
            (event_type,message,p1,p2))
        await self.conn.commit()

    async def get_recent_events(self, limit=50):
        async with self.conn.execute(
            "SELECT * FROM events ORDER BY created_at DESC LIMIT ?", (limit,)) as c:
            return await c.fetchall()

    # ── Admin ─────────────────────────────────────────────────────────────────

    async def change_password(self, pid, pw):
        await self.conn.execute(
            "UPDATE players SET password_hash=? WHERE id=?", (self.hash_password(pw),pid))
        await self.conn.commit()

    async def set_alignment(self, pid, alignment_char):
        await self.conn.execute(
            "UPDATE players SET alignment=? WHERE id=?", (alignment_char,pid))
        await self.conn.commit()

    async def delete_player(self, pid):
        # Events outlive their players: unlink them, or the foreign key blocks this
        for col in ("player1_id", "player2_id"):
            await self.conn.execute(f"UPDATE events SET {col}=NULL WHERE {col}=?", (pid,))
        await self.conn.execute("DELETE FROM players WHERE id=?", (pid,))
        await self.conn.commit()

    async def delete_old_accounts(self, days) -> int:
        cutoff = int(time.time()) - int(days*86400)
        async with self.conn.execute(
            "SELECT COUNT(*) as n FROM players WHERE is_online=0 AND last_login<?", (cutoff,)) as c:
            row = await c.fetchone()
            count = row["n"] if row else 0
        for col in ("player1_id", "player2_id"):
            await self.conn.execute(
                f"UPDATE events SET {col}=NULL WHERE {col} IN "
                "(SELECT id FROM players WHERE is_online=0 AND last_login<?)", (cutoff,))
        await self.conn.execute(
            "DELETE FROM players WHERE is_online=0 AND last_login<?", (cutoff,))
        await self.conn.commit()
        return count

    async def set_admin(self, pid, is_admin):
        await self.conn.execute(
            "UPDATE players SET is_admin=? WHERE id=?", (int(is_admin),pid))
        await self.conn.commit()

    async def update_username(self, pid, new_username):
        await self.conn.execute(
            "UPDATE players SET username=? WHERE id=?", (new_username, pid))
        await self.conn.commit()

    async def update_class(self, pid, new_class):
        await self.conn.execute(
            "UPDATE players SET class=? WHERE id=?", (new_class,pid))
        await self.conn.commit()

    async def commit(self):
        """Explicit commit — call after bulk updates."""
        await self.conn.commit()

    async def get_player_any_network(self, username: str):
        """Look up a player by username across all networks (global uniqueness)."""
        async with self.conn.execute(
            "SELECT * FROM players WHERE username=? COLLATE NOCASE LIMIT 1",
            (username,)
        ) as c:
            return await c.fetchone()
