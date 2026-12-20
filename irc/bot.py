"""irc/bot.py — IRC adapter. All player commands via PM only."""
import asyncio, base64, collections, logging, time
from typing import Optional
from engine.game_engine import GameEngine, Broadcast, resolve_bot_tags
from version import __version__, REPO_URL
import updatecheck

log = logging.getLogger(__name__)

PING_AFTER   = 120   # secs of silence from the server before we PING it
PING_TIMEOUT = 60    # secs it then gets to say anything before we reconnect

class IRCBot:
    def __init__(self, network_name, host, port, channel, nick, engine,
                 nickserv_pass=None, server_pass=None, use_ssl=False, tls_verify=True,
                 reconnect_delay=30, modes="+i", sasl_username=None, sasl_password=None,
                 nick_recover=None, connect_commands=None, nickserv_target="NickServ",
                 nick_regain_tries=12):
        self.network_name    = network_name
        self.host, self.port = host, port
        self.channel         = channel
        self.nick            = nick
        self.current_nick    = nick
        self.engine          = engine
        # SASL may reuse nickserv_pass (it goes to the server), but IDENTIFY never
        # borrows sasl_password: a SASL-only config must not PRIVMSG its password.
        self.sasl_username   = sasl_username
        self.sasl_password   = sasl_password or nickserv_pass
        self.nickserv_pass   = nickserv_pass
        self.nickserv_target = nickserv_target or "NickServ"  # e.g. NickServ@services.dal.net
        self.nick_recover    = list(nick_recover or [])      # raw lines, $nick = configured nick
        self.connect_commands = list(connect_commands or [])  # raw lines sent after 001
        self.nick_regain_tries = nick_regain_tries   # 5-minute retries while off our nick; 0 = forever
        self._regain_tries   = 0
        self.server_pass     = server_pass
        self.use_ssl         = use_ssl
        self.tls_verify      = tls_verify
        self.reconnect_delay = reconnect_delay
        self.modes           = modes
        self._reader         = None
        self._writer         = None
        self._connected      = False
        self._send_queue     = asyncio.Queue()
        self.broadcast_callback = None   # set by BotManager
        self.manager            = None   # set by BotManager (for sibling lookup)
        self._members: dict = {}         # lower-case nick -> nick!user@host ("" until WHO says)
        self._relogin = None             # players to log back in when the channel WHO ends
        self._registered     = False     # per-connection state, reset in _connect
        self._joined         = False     # in our channel
        self._join_at        = 0         # when _join_loop may next send JOIN
        self._sasl_ok        = False
        self._sasl_rejected  = False
        self._regain_tries   = 0

    async def run(self):
        while True:
            self.engine.net_down(self.network_name)   # until we're back in the channel
            try:
                await self._connect()
                await self._run_connection()
            except Exception as e:
                log.error(f"[{self.network_name}] {e}", exc_info=True)
            finally:
                self._connected = False
                if self._writer: self._writer.close()
                self._writer = None
            log.info(f"[{self.network_name}] Reconnecting in {self.reconnect_delay}s...")
            await asyncio.sleep(self.reconnect_delay)

    async def _run_connection(self):
        """Run the connection's loops until one of them ends, then stop the rest:
        a lost link is only noticed by the loop that was using it."""
        tasks = [asyncio.create_task(c) for c in (
            self._recv_loop(), self._send_loop(), self._regain_loop(), self._join_loop())]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks: t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        for t in done: t.result()   # raise what ended it, if anything did

    async def _connect(self):
        log.info(f"[{self.network_name}] Connecting to {self.host}:{self.port}")
        if self.use_ssl:
            import ssl as _ssl
            ctx = _ssl.create_default_context()
            if not self.tls_verify:
                ctx.check_hostname = False
                ctx.verify_mode = _ssl.CERT_NONE
            self._reader, self._writer = await asyncio.open_connection(
                self.host, self.port, ssl=ctx)
        else:
            self._reader, self._writer = await asyncio.open_connection(
                self.host, self.port)
        self._connected = True
        if self.server_pass: await self._raw(f"PASS {self.server_pass}")
        self.current_nick = self.nick   # fresh connection: start from the configured nick
        self._registered  = False
        self._joined      = False
        self._join_at     = 0
        self._members     = {}
        self._relogin     = None
        self._sasl_ok     = False
        self._sasl_rejected = False   # server refused our SASL password (904)
        self._regain_tries = 0
        self._cap_ls = {}
        # Ask for chghost so a services vhost change arrives as CHGHOST instead of
        # a fake PART/JOIN (which would cost the player a part penalty and a quest).
        # Servers without CAP just ignore it and register normally.
        await self._raw("CAP LS 302")
        await self._raw(f"NICK {self.nick}")
        await self._raw(f"USER multirpg 0 * :Multi IdleRPG Bot")

    async def _readline(self):
        """Next line from the server. A link that died without being closed just
        goes quiet, so PING a silent server and give up if it stays silent."""
        try:
            return await asyncio.wait_for(self._reader.readline(), PING_AFTER)
        except asyncio.TimeoutError:
            await self._raw(f"PING :{self.network_name}")
        try:
            return await asyncio.wait_for(self._reader.readline(), PING_TIMEOUT)
        except asyncio.TimeoutError:
            raise ConnectionError(f"no reply to PING in {PING_TIMEOUT}s") from None

    async def _recv_loop(self):
        while self._connected:
            try:
                line = await self._readline()
            except asyncio.CancelledError: break
            except Exception as e:
                log.error(f"[{self.network_name}] recv: {e}"); break
            if not line: break
            try:
                await self._handle_line(line.decode("utf-8", "replace").rstrip("\r\n"))
            except asyncio.CancelledError: break
            except ConnectionError as e:
                log.error(f"[{self.network_name}] recv: {e}"); break
            except Exception as e:   # one bad line mustn't cost us the connection
                log.error(f"[{self.network_name}] Error handling a line: {e}", exc_info=True)

    async def _send_loop(self):
        log.info(f"[{self.network_name}] _send_loop started")
        while self._connected:
            try:
                line = await asyncio.wait_for(self._send_queue.get(), timeout=1.0)
                log.info(f"[{self.network_name}] _send_loop sending: {line[:80]}")
                await self._raw(line)
                await asyncio.sleep(0.5)
            except asyncio.TimeoutError: continue
            except asyncio.CancelledError: break
        log.info(f"[{self.network_name}] _send_loop exited")

    def find_bot(self, network_name):
        """Return the sibling bot connected to `network_name` (case-insensitive),
        or None if there's no such network or no manager is attached."""
        if not self.manager:
            return self if network_name.lower() == self.network_name.lower() else None
        for bot in self.manager.bots:
            if bot.network_name.lower() == network_name.lower():
                return bot
        return None

    async def _raw(self, line):
        if self._writer:
            self._writer.write((line + "\r\n").encode("utf-8"))
            await self._writer.drain()

    async def voice_user(self, nick):
        """Voice a user in the channel (+v). Silently ignored if bot has no ops."""
        await self._raw(f"MODE {self.channel} +v {nick}")

    async def say(self, msg):
        if self.engine.silent in (1, 3): return   # channel msgs suppressed
        for chunk in _split(msg):
            await self._send_queue.put(f"PRIVMSG {self.channel} :{chunk}")

    async def notice_nick(self, nick, msg):
        if self.engine.silent in (2, 3): return   # private msgs suppressed
        for chunk in _split(msg):
            await self._send_queue.put(f"NOTICE {nick} :{chunk}")

    async def privmsg_nick(self, nick, msg):
        if self.engine.silent in (2, 3): return   # private msgs suppressed
        for chunk in _split(msg):
            await self._send_queue.put(f"PRIVMSG {nick} :{chunk}")

    def _bot_nick_for(self, network):
        """Current bot nick on the given network (this one or a sibling)."""
        manager = getattr(self, "manager", None)
        for bot in (manager.bots if manager else [self]):
            if bot.network_name == network:
                return bot.current_nick
        return None

    async def deliver(self, b: Broadcast):
        """Called by BotManager to route cross-network broadcasts."""
        if b.scope in ("all", "network") and (b.scope == "all" or b.network == self.network_name):
            text = resolve_bot_tags(b.message, self._bot_nick_for)
            log.info(f"[{self.network_name}] deliver -> say: {text[:80]}")
            await self.say(text)
        elif b.scope == "notice" and b.network == self.network_name and b.nick:
            await self.notice_nick(b.nick, b.message)

    # ── IRC line parser ───────────────────────────────────────────────────────

    async def _handle_line(self, line):
        parts = line.split()
        if not parts: return

        # PING
        if parts[0].upper() == "PING":
            await self._raw(f"PONG {parts[1]}" if len(parts) > 1 else "PONG")
            return

        # AUTHENTICATE + — the server is ready for our SASL PLAIN credentials
        if parts[0].upper() == "AUTHENTICATE":
            u, pw = self.sasl_username, self.sasl_password
            blob  = base64.b64encode(f"{u}\0{u}\0{pw}".encode()).decode()
            for i in range(0, len(blob), 400):
                await self._raw(f"AUTHENTICATE {blob[i:i+400]}")
            if len(blob) % 400 == 0:
                await self._raw("AUTHENTICATE +")
            return

        if len(parts) > 1:
            cmd2 = parts[1]

            # CAP — :server CAP <nick> LS [*] :caps  /  ACK|NAK :caps
            if cmd2 == "CAP" and len(parts) > 3:
                sub = parts[3].upper()
                if sub == "LS":
                    more = len(parts) > 5 and parts[4] == "*"
                    caps = " ".join(parts[5 if more else 4:]).lstrip(":").split()
                    for c in caps:
                        name, _, value = c.partition("=")
                        self._cap_ls[name] = value
                    if not more:
                        want = [c for c in ("chghost",) if c in self._cap_ls]
                        if self.sasl_username and self.sasl_password:
                            mechs = self._cap_ls.get("sasl")
                            if mechs is None:
                                log.warning(f"[{self.network_name}] Server has no SASL; "
                                            f"{self._fallback()}")
                            elif mechs and "PLAIN" not in mechs.upper().split(","):
                                log.warning(f"[{self.network_name}] Server SASL lacks PLAIN "
                                            f"({mechs}); {self._fallback()}")
                            else:
                                want.append("sasl")
                        await self._raw(f"CAP REQ :{' '.join(want)}" if want else "CAP END")
                elif sub == "ACK":
                    acked = " ".join(parts[4:]).lstrip(":").split()
                    if "sasl" in acked:
                        await self._raw("AUTHENTICATE PLAIN")   # CAP END once SASL is done
                    else:
                        await self._raw("CAP END")
                elif sub == "NAK":
                    await self._raw("CAP END")
                return

            # 903 — SASL success; 902/904/905/906/907 — failed or not possible
            if cmd2 == "903":
                self._sasl_ok = True
                log.info(f"[{self.network_name}] SASL authentication successful")
                await self._raw("CAP END")
                return
            if cmd2 in ("902", "904", "905", "906", "907"):
                # 904 = wrong credentials: IDENTIFY with that same password is pointless
                self._sasl_rejected = cmd2 == "904"
                log.error(f"[{self.network_name}] SASL failed ({cmd2}: "
                          f"{' '.join(parts[3:]).lstrip(':')}); {self._fallback()}")
                await self._raw("CAP END")
                return

            # 001 — welcome / registered
            if cmd2 == "001":
                if len(parts) > 2: self.current_nick = parts[2]   # the nick the server really gave us
                self._join_at = time.time() + 60   # we JOIN below; _join_loop only retries
                self._registered = True
                log.info(f"[{self.network_name}] Registered. Joining {self.channel}")
                taken = self.current_nick.lower() != self.nick.lower()
                # With the nick taken and nick_recover set, identify once it's back
                # (see the own-NICK handler): IDENTIFY on the fallback nick is useless.
                if self._can_identify() and not (taken and self.nick_recover):
                    await self._identify()
                    await asyncio.sleep(2)
                for line in self.connect_commands:
                    await self._raw(line.replace("$nick", self.nick))
                if self.modes:
                    await self._raw(f"MODE {self.current_nick} {self.modes}")
                if taken and self.nick_recover:
                    log.info(f"[{self.network_name}] {self.nick} is taken; running nick_recover")
                    await self._recover_nick()
                await self._raw(f"JOIN {self.channel}")
                return

            # 433 — nick in use. While registering, try nick_; once registered
            # it's a failed regain, so just keep the nick we have.
            if cmd2 == "433":
                if not self._registered:
                    self.current_nick += "_"
                    await self._raw(f"NICK {self.current_nick}")
                return

            # 353 — NAMES: :server 353 botnick = #chan :@nick +nick
            if cmd2 == "353":
                if len(parts) > 5 and self._is_chan(parts[4]):
                    for n in " ".join(parts[5:]).lstrip(":").split():
                        n = n.lstrip("~&@%+!")
                        self._members.setdefault(n.lower(), "")
                return

            # 352 — WHO reply: :server 352 botnick #chan user host server nick H :0 realname
            if cmd2 == "352":
                if len(parts) >= 8 and self._is_chan(parts[3]):
                    self._members[parts[7].lower()] = f"{parts[7]}!{parts[4]}@{parts[5]}"
                return

            # 315 — end of WHO
            if cmd2 == "315":
                if self._relogin is None or len(parts) < 4 or not self._is_chan(parts[3]):
                    return
                logged_in, absent = await self._relogin_members()
                # Absent questers get a grace period before leaving the quest
                await self._deliver_local(self.engine.quest_absent(absent, self.channel))
                # Announce summary then voice
                if logged_in:
                    n = len(logged_in)
                    header = (
                        f"{n} user{'s' if n != 1 else ''} automatically logged in "
                        f"on {self.network_name}."
                    )
                    if n > 10:
                        # Too many to list — just the count
                        await self.say(header)
                    else:
                        # Split nick list across lines of ~400 chars each
                        line_limit = 400
                        nick_str   = ", ".join(logged_in)
                        if len(header) + 1 + len(nick_str) <= line_limit:
                            await self.say(f"{header} {nick_str}")
                        else:
                            await self.say(header)
                            chunk, buf = [], ""
                            for nick in logged_in:
                                candidate = buf + (", " if buf else "") + nick
                                if len(candidate) > line_limit:
                                    await self.say(buf)
                                    buf = nick
                                else:
                                    buf = candidate
                            if buf:
                                await self.say(buf)
                online = await self.engine.db.get_online_players()
                net_online = [p for p in online if p["network"] == self.network_name]
                if net_online:
                    # Delay for voicing — services need time to grant ops
                    await asyncio.sleep(5)
                    for p in net_online:
                        if p.get("current_nick"):
                            await self.voice_user(p["current_nick"])
                return

        # Lines below need a proper :prefix
        if not line.startswith(":"):
            return

        prefix   = parts[0][1:]   # strip leading :
        command  = parts[1].upper() if len(parts) > 1 else ""
        usernick = prefix.split("!")[0] if "!" in prefix else prefix

        self._track(command, parts, prefix, usernick)

        # ── JOIN ─────────────────────────────────────────────────────────────
        if command == "JOIN":
            if len(parts) < 3 or not self._is_chan(parts[2]): return
            if usernick.lower() == self.current_nick.lower():
                log.info(f"[{self.network_name}] Joined {self.channel}.")
                self._joined = True
                # The WHO tells us who is here, and who of those online before still is
                self._relogin = await self.engine.db.get_previously_online(self.network_name)
                log.info(f"[{self.network_name}] {len(self._relogin)} previously online — sending WHO")
                # Small delay: some servers (especially older ircds like DALnet) respond to
                # an immediate WHO with an empty 315 because the channel burst hasn't fully
                # synced yet.  Two seconds is enough for the memberlist to settle.
                await asyncio.sleep(2)
                await self._raw(f"WHO {self.channel}")
                self.engine.mark_joined()
                self.engine.net_up(self.network_name)
                return

            if "!" not in prefix: return
            # Online under the nick of someone who only joins now: we missed them
            # leaving. (While a relogin is pending, the end of WHO sorts it out.)
            p = await self.engine.db.get_player_by_nick(usernick, self.network_name)
            if p and p["is_online"]:
                if self._relogin is not None or p["userhost"] == prefix: return
                await self.engine.db.set_offline(p["id"])
                log.info(f"[{self.network_name}] {p['username']} was gone — logged out")
                await self._deliver_local(self.engine.quest_absent([p], self.channel))

            # ── Auto-login by userhost when a player joins the channel ──
            p = (await self.engine.db.get_player_by_userhost(prefix, self.network_name)
                 or await self._player_by_host(prefix))
            if p:
                await self.engine.db.set_online(p["id"], usernick, self.channel, prefix)
                log.info(
                    f"[{self.network_name}] Auto-login: {usernick} ({prefix}) → {p['username']}")
                await self.say(
                    f"{usernick} reconnected and was automatically logged in "
                    f"as {p['username']}."
                )
                await self.voice_user(usernick)
            return

        # Our own nick change (a regain, or services renaming us): follow it
        if command == "NICK" and usernick.lower() == self.current_nick.lower():
            new_nick = parts[2].lstrip(":") if len(parts) > 2 else ""
            if new_nick:
                regained = (new_nick.lower() == self.nick.lower()
                            and self.current_nick.lower() != self.nick.lower())
                self.current_nick = new_nick
                if regained: self._regain_tries = 0
                if regained and self._can_identify():
                    # Back on our nick without SASL: identify for it now
                    await self._identify()
            return

        # We were kicked (or made to part): the channel is out of sight until
        # _join_loop gets us back in and the WHO sorts out who is still there
        if command in ("KICK", "PART") and len(parts) > 2:
            gone = (parts[3] if len(parts) > 3 else "") if command == "KICK" else usernick
            if gone.lower() == self.current_nick.lower():
                if parts[2].lstrip(":").lower() == self.channel.lower():
                    log.warning(f"[{self.network_name}] No longer in {self.channel}: {line}")
                    self._joined  = False
                    self._members = {}
                    self._relogin = None
                    self._join_at = time.time() + 5
                    self.engine.net_down(self.network_name)
                return

        # Ignore our own messages for all other commands
        if usernick == self.current_nick:
            return

        # ── CHGHOST ───────────────────────────────────────────────────────────
        # :nick!olduser@oldhost CHGHOST newuser newhost — not a part, just track it
        if command == "CHGHOST":
            if len(parts) > 3:
                p = await self.engine.db.get_player_by_nick(usernick, self.network_name)
                if p and p["is_online"]:
                    uh = f"{usernick}!{parts[2]}@{parts[3].lstrip(':')}"
                    await self.engine.db.update_userhost(p["id"], uh)
                    log.info(f"[{self.network_name}] CHGHOST {p['username']}: {uh}")
            return

        # ── PRIVMSG ───────────────────────────────────────────────────────────
        if command == "PRIVMSG":
            target = parts[2] if len(parts) > 2 else ""
            text   = " ".join(parts[3:])[1:] if len(parts) > 3 else ""
            uh     = prefix if "!" in prefix else usernick
            if target.lower() == self.current_nick.lower():
                # PM to bot → command handler
                await self._handle_pm(usernick, text, userhost=uh)
            elif target == self.channel:
                # Channel message from player → penalty
                await self._deliver_local(
                    await self.engine.on_message(usernick, self.network_name, text))

        elif command == "NOTICE":
            target = parts[2] if len(parts) > 2 else ""
            text   = " ".join(parts[3:])[1:] if len(parts) > 3 else ""
            if target == self.channel:
                await self._deliver_local(
                    await self.engine.on_notice(usernick, self.network_name, text))

        elif command == "PART":
            if len(parts) < 3 or not self._is_chan(parts[2]): return
            await self._deliver_local(
                await self.engine.on_part(usernick, self.network_name))

        elif command == "QUIT":
            await self._regain_nick(usernick)
            await self._deliver_local(
                await self.engine.on_quit(usernick, self.network_name))

        elif command == "NICK":
            new_nick = parts[2].lstrip(":") if len(parts) > 2 else ""
            await self._regain_nick(usernick)
            if new_nick:
                await self._deliver_local(
                    await self.engine.on_nick_change(
                        usernick, new_nick, self.network_name))
                # Keep the stored host's nick current: auto-login matches all of it
                p = await self.engine.db.get_player_by_nick(new_nick, self.network_name)
                if p and p["is_online"] and "!" in prefix:
                    await self.engine.db.update_userhost(
                        p["id"], f"{new_nick}!{prefix.split('!', 1)[1]}")

        elif command == "KICK":
            kicked = parts[3] if len(parts) > 3 else ""
            if kicked and self._is_chan(parts[2]):
                await self._deliver_local(
                    await self.engine.on_kick(kicked, self.network_name))

    # ── Who is in the channel ─────────────────────────────────────────────────

    def _is_chan(self, name) -> bool:
        return name.lstrip(":").lower() == self.channel.lower()

    def _in_channel(self, nick) -> bool:
        return nick.lower() in self._members

    def _track(self, command, parts, prefix, usernick):
        """Keep _members in step with the channel (filled by NAMES and WHO)."""
        who = usernick.lower()
        if command == "QUIT":
            self._members.pop(who, None)
        elif len(parts) < 3:
            return
        elif command == "JOIN" and self._is_chan(parts[2]):
            if who == self.current_nick.lower(): self._members = {}
            self._members[who] = prefix if "!" in prefix else ""
        elif command == "PART" and self._is_chan(parts[2]):
            self._members.pop(who, None)
        elif command == "KICK" and len(parts) > 3 and self._is_chan(parts[2]):
            self._members.pop(parts[3].lower(), None)
        elif command == "NICK" and who in self._members:
            new  = parts[2].lstrip(":")
            host = self._members.pop(who).partition("!")[2]
            self._members[new.lower()] = f"{new}!{host}" if host else ""
        elif command == "CHGHOST" and len(parts) > 3 and who in self._members:
            self._members[who] = f"{usernick}!{parts[2]}@{parts[3].lstrip(':')}"

    async def _player_by_host(self, prefix):
        """The offline player to log in for someone who joined on another nick.
        user@host will do, but only if it can't be anyone else: one character has
        it, and nobody else in the channel does."""
        if self._relogin is not None: return None   # not everyone's host is known yet
        host = prefix.partition("!")[2]
        if sum(uh.partition("!")[2] == host for uh in self._members.values()) != 1:
            return None
        players = await self.engine.db.get_players_by_host(host, self.network_name)
        if len(players) != 1 or players[0]["is_online"]: return None
        return players[0]

    async def who_login(self, players):
        """Log `players` back in if a fresh WHO finds them in the channel, out if not."""
        if not self._joined: return
        self._relogin = players
        await self._raw(f"WHO {self.channel}")

    async def _relogin_members(self) -> tuple:
        """End of WHO: match the waiting players to the people in the channel.
        Returns (nicks logged in, players logged out)."""
        db = self.engine.db
        players = [p for p in [await db.get_player_by_id(x["id"]) for x in self._relogin] if p]
        self._relogin = None
        here = {uh for n, uh in self._members.items()
                if uh and n != self.current_nick.lower()}
        # One character per nick: with several to choose from, the latest one wins
        players.sort(key=lambda p: (p["is_online"], p["last_login"]), reverse=True)
        matched = {}   # nick!user@host -> player
        for p in players:
            if p["userhost"] in here: matched.setdefault(p["userhost"], p)
        # A changed nick: user@host will do, but only if it can't be anyone else
        # (people behind a bouncer or webchat may share one)
        host = lambda uh: (uh or "").partition("!")[2]
        n_players = collections.Counter(host(p["userhost"]) for p in players)
        n_here    = collections.Counter(host(uh) for uh in here)
        by_host   = {host(uh): uh for uh in here}
        for p in players:
            h = host(p["userhost"])
            if h and n_players[h] == 1 and n_here[h] == 1:
                matched.setdefault(by_host[h], p)
        logged_in, done = [], set()
        for uh, p in matched.items():
            nick  = uh.split("!", 1)[0]
            other = await db.get_player_by_nick(nick, self.network_name)
            if (other and other["is_online"] and other["id"] != p["id"]
                    and other["id"] not in {x["id"] for x in players}):
                continue   # logged in as someone else in the meantime
            await db.set_online(p["id"], nick, self.channel, uh)
            log.info(f"[{self.network_name}] Auto-login: {p['username']} ({uh})")
            logged_in.append(nick)
            done.add(p["id"])
        absent = [p for p in players if p["id"] not in done]
        for p in absent:
            if p["is_online"]:
                await db.set_offline(p["id"])
                log.info(f"[{self.network_name}] {p['username']} not in channel — logged out")
        return logged_in, absent

    async def _recover_nick(self):
        """nick_recover if configured, else a plain NICK."""
        for line in self.nick_recover or ["NICK $nick"]:
            await self._raw(line.replace("$nick", self.nick))

    async def _regain_loop(self):
        """While we're off our configured nick, retry every 5 minutes, up to
        nick_regain_tries times (0 = forever). IDENTIFY resets the count."""
        while self._connected:
            await asyncio.sleep(300)
            if not (self._connected and self._registered): continue
            if self.current_nick.lower() == self.nick.lower(): continue
            limit = self.nick_regain_tries
            if limit and self._regain_tries >= limit: continue
            self._regain_tries += 1
            log.info(f"[{self.network_name}] Trying to regain {self.nick} "
                     f"({self._regain_tries}/{limit or '∞'})")
            if limit and self._regain_tries == limit:
                log.warning(f"[{self.network_name}] Last try for {self.nick}; "
                            "an admin can run IDENTIFY to try again")
            await self._recover_nick()

    async def _join_loop(self):
        """Keep trying to join while we're not in the channel: 5 seconds after a
        kick, then every minute (we may be banned, or the channel invite-only)."""
        while self._connected:
            await asyncio.sleep(1)
            if not self._registered or self._joined or time.time() < self._join_at: continue
            self._join_at = time.time() + 60
            log.info(f"[{self.network_name}] Not in {self.channel}; trying to join")
            await self._raw(f"JOIN {self.channel}")

    async def cmd_identify(self) -> str:
        """Admin IDENTIFY: identify to services, or run nick_recover when we're
        off our nick (identifying follows once it's back)."""
        if not (self._connected and self._registered):
            return f"Not connected to {self.network_name}."
        if self.current_nick.lower() != self.nick.lower():
            self._regain_tries = 0
            await self._recover_nick()
            how = "ran nick_recover" if self.nick_recover else f"sent NICK {self.nick}"
            msg = f"{self.network_name}: {self.nick} is taken (I'm {self.current_nick}), {how}."
            if self._can_identify():
                msg += " I'll identify once it's back."
            return msg
        if not self.nickserv_pass:
            return f"{self.network_name}: no nickserv_pass set."
        await self._identify()
        return f"{self.network_name}: sent IDENTIFY to {self.nickserv_target}."

    def _can_identify(self) -> bool:
        """IDENTIFY only with an explicit nickserv_pass, not after SASL logged us
        in, and not with the very password SASL just had refused."""
        if not self.nickserv_pass or self._sasl_ok: return False
        return not (self._sasl_rejected and self.nickserv_pass == self.sasl_password)

    def _fallback(self) -> str:
        return ("falling back to NickServ IDENTIFY" if self._can_identify()
                else "carrying on unidentified")

    async def _identify(self):
        await self._raw(f"PRIVMSG {self.nickserv_target} :IDENTIFY {self.nickserv_pass}")

    async def _regain_nick(self, gone):
        """Whoever held our configured nick quit or changed nick: take it back."""
        if (gone.lower() == self.nick.lower()
                and self.current_nick.lower() != self.nick.lower()):
            await self._raw(f"NICK {self.nick}")

    # ── PM command dispatcher ─────────────────────────────────────────────────

    async def _handle_pm(self, nick, text, userhost=""):
        parts = text.strip().split()
        if not parts: return
        cmd, args = parts[0].upper(), parts[1:]

        async def reply(msg): await self.privmsg_nick(nick, msg)

        try:
            await self._dispatch_pm(nick, cmd, args, reply, userhost)
        except Exception as e:
            log.error(f"[{self.network_name}] PM command error ({cmd}): {e}", exc_info=True)
            await reply(f"An error occurred processing your command.")

    async def _dispatch_pm(self, nick, cmd, args, reply, userhost=""):

        # ── Account ───────────────────────────────────────────────────────────

        if cmd == "REGISTER":
            if len(args) < 3:
                await reply("Usage: REGISTER <username> <password> <class>")
                await reply("Example: REGISTER PotHead toke420 420th Level Puffmage")
                return
            if not self._in_channel(nick): await reply(f"Join {self.channel} first."); return
            ok, priv, broadcasts = await self.engine.on_register(
                args[0], self.network_name, nick, self.channel,
                args[1], " ".join(args[2:]), userhost=userhost)
            await reply(priv)
            await self._deliver_local(broadcasts)
            if ok:
                await self.voice_user(nick)

        elif cmd == "LOGIN":
            if len(args) < 2:
                await reply("Usage: LOGIN <username> <password>"); return
            if not self._in_channel(nick): await reply(f"Join {self.channel} first."); return
            ok, msg, broadcasts = await self.engine.on_login(
                args[0], self.network_name, nick, self.channel,
                args[1], userhost=userhost)
            await reply(msg)
            await self._deliver_local(broadcasts)
            if ok:
                await self.voice_user(nick)

        elif cmd == "LOGOUT":
            broadcasts = await self.engine.on_logout(nick, self.network_name)
            await self._deliver_local(broadcasts)
            if not broadcasts: await reply("You are not logged in.")

        elif cmd == "NEWPASS":
            if not args: await reply("Usage: NEWPASS <password>"); return
            await reply(await self.engine.cmd_newpass(nick, self.network_name, args[0]))

        elif cmd == "ALIGN":
            if not args: await reply("Usage: ALIGN <good|neutral|evil>"); return
            msg, broadcasts = await self.engine.cmd_align(
                nick, self.network_name, args[0].lower())
            await reply(msg)
            await self._deliver_local(broadcasts)

        elif cmd == "REMOVEME":
            msg, broadcasts = await self.engine.cmd_removeme(nick, self.network_name)
            await reply(msg)
            await self._deliver_local(broadcasts)

        # ── Info ──────────────────────────────────────────────────────────────

        elif cmd == "STATUS":
            target = args[0] if args else None
            await reply(await self.engine.cmd_status(nick, self.network_name, target))

        elif cmd == "WHOAMI":
            await reply(await self.engine.cmd_whoami(nick, self.network_name))

        elif cmd == "QUEST":
            await reply(await self.engine.cmd_quest())

        elif cmd == "FORCEQUEST":
            if not await self._is_admin(nick, userhost): await reply("Access denied."); return
            bcast = await self.engine.cmd_forcequest()
            if bcast:
                await self._deliver_local(bcast)
            else:
                await reply("Could not start quest.")

        elif cmd == "TOP":
            players = await self.engine.db.get_all_players()
            if not players: await reply("No players yet."); return
            from engine.game_engine import fmt_time
            for i, p in enumerate(players[:5], 1):
                isum = await self.engine.db.get_item_sum(p["id"])
                await reply(
                    f"{i}. {p['username']}@{p['network']} — "
                    f"Lv.{p['level']} {p['class']} | "
                    f"Items: {isum} | TTL: {fmt_time(p['ttl'])}")

        elif cmd == "HELP":
            for line in [
                "MultiRPG commands (all via PM to the bot):",
                "  REGISTER <username> <password> <class>  — Create account",
                "  LOGIN <username> <password>              — Log in",
                "  LOGOUT                                   — Log out (penalty!)",
                "  STATUS [username]                        — Show stats",
                "  WHOAMI                                   — Short status",
                "  QUEST                                    — Active quest info",
                "  TOP                                      — Top 5 players",
                "  VERSION                                  — Show the bot version",
                "  NEWPASS <password>                       — Change password",
                "  ALIGN <good|neutral|evil>                — Change alignment",
                "  REMOVEME                                 — Delete account",
                "Talking in channel, parting, quitting, nick changes = penalty!",
                "Admin commands: HOG FORCEQUEST RELOGIN FORCELOGIN IDENTIFY ENDROUND PUSH CHPASS CHCLASS CHUSER PAUSE SILENT CLEARQ DEL DELOLD MKADMIN DELADMIN",
                f"Running MultiRPG v{__version__} :: Source: {REPO_URL}",
            ]: await reply(line)

        elif cmd == "VERSION":
            await reply(updatecheck.describe(__version__, await updatecheck.latest_version()))

        # ── Admin ─────────────────────────────────────────────────────────────

        elif cmd == "HOG":
            if not await self._is_admin(nick, userhost): await reply("Access denied."); return
            await self._deliver_local(await self.engine.cmd_hog(nick, self.network_name))

        elif cmd == "PUSH":
            if not await self._is_admin(nick, userhost): await reply("Access denied."); return
            if len(args) < 2 or not args[1].lstrip("-").isdigit():
                await reply("Usage: PUSH <username> <seconds>"); return
            msg, broadcasts = await self.engine.cmd_push(
                nick, self.network_name, args[0], int(args[1]))
            await reply(msg)
            await self._deliver_local(broadcasts)

        elif cmd == "CHPASS":
            if not await self._is_admin(nick, userhost): await reply("Access denied."); return
            if len(args) < 2: await reply("Usage: CHPASS <username> <password>"); return
            await reply(await self.engine.cmd_chpass(args[0], args[1]))

        elif cmd == "CHCLASS":
            if not await self._is_admin(nick, userhost): await reply("Access denied."); return
            if len(args) < 2: await reply("Usage: CHCLASS <username> <class>"); return
            await reply(await self.engine.cmd_chclass(args[0], " ".join(args[1:])))

        elif cmd == "DEL":
            if not await self._is_admin(nick, userhost): await reply("Access denied."); return
            if not args: await reply("Usage: DEL <username>"); return
            msg, broadcasts = await self.engine.cmd_del(nick, args[0])
            await reply(msg)
            await self._deliver_local(broadcasts)

        elif cmd == "DELOLD":
            if not await self._is_admin(nick, userhost): await reply("Access denied."); return
            if not args or not args[0].replace(".", "").isdigit():
                await reply("Usage: DELOLD <days>"); return
            await reply(await self.engine.cmd_delold(float(args[0])))

        elif cmd == "MKADMIN":
            if not await self._is_admin(nick, userhost): await reply("Access denied."); return
            if not args: await reply("Usage: MKADMIN <username>"); return
            await reply(await self.engine.cmd_setadmin(args[0], True))

        elif cmd == "DELADMIN":
            if not await self._is_admin(nick, userhost): await reply("Access denied."); return
            if not args: await reply("Usage: DELADMIN <username>"); return
            await reply(await self.engine.cmd_setadmin(args[0], False))

        elif cmd == "CHUSER":
            if not await self._is_admin(nick, userhost): await reply("Access denied."); return
            if len(args) < 2: await reply("Usage: CHUSER <username> <new name>"); return
            await reply(await self.engine.cmd_chuser(args[0], args[1]))

        elif cmd == "PAUSE":
            if not await self._is_admin(nick, userhost): await reply("Access denied."); return
            await reply(self.engine.cmd_pause())

        elif cmd == "SILENT":
            if not await self._is_admin(nick, userhost): await reply("Access denied."); return
            if not args or args[0] not in ("0","1","2","3"):
                await reply("Usage: SILENT <0|1|2|3>  (0=all on, 1=no chan, 2=no pm, 3=all off)")
                return
            await reply(self.engine.cmd_silentmode(int(args[0])))

        elif cmd == "RELOGIN":
            if not await self._is_admin(nick, userhost): await reply("Access denied."); return
            await reply(self.engine.cmd_relogin())

        elif cmd == "ENDROUND":
            if not await self._is_admin(nick, userhost): await reply("Access denied."); return
            broadcasts = await self.engine.cmd_endround()
            if broadcasts:
                await reply("Round end scheduled — the realm resets in 60 seconds.")
                await self._deliver_local(broadcasts)
            else:
                await reply("A round reset is already in progress.")

        elif cmd == "IDENTIFY":
            if not await self._is_admin(nick, userhost): await reply("Access denied."); return
            net = args[0] if args else self.network_name
            bot = self.find_bot(net)
            if not bot: await reply(f"No such network {net}."); return
            await reply(await bot.cmd_identify())

        elif cmd == "FORCELOGIN":
            if not await self._is_admin(nick, userhost): await reply("Access denied."); return
            if len(args) < 3:
                await reply("Usage: FORCELOGIN <character> <nick> <network>")
                await reply("Example: FORCELOGIN Manderz Amanda SwiftIRC")
                return
            bot = self.find_bot(args[2])
            if not bot: await reply(f"No such network {args[2]}."); return
            if not bot._in_channel(args[1]):
                await reply(f"{args[1]} is not in {bot.channel} on {bot.network_name}."); return
            uh = bot._members[args[1].lower()]
            if not uh:
                await reply(f"I don't know {args[1]}'s host yet. Try again in a few seconds."); return
            msg, broadcasts = await self.engine.cmd_forcelogin(
                args[0], uh.split("!", 1)[0], bot.network_name, bot.channel, uh)
            await reply(msg)
            await bot._deliver_local(broadcasts)

        elif cmd == "CLEARQ":
            if not await self._is_admin(nick, userhost): await reply("Access denied."); return
            count = self._send_queue.qsize()
            self._send_queue = __import__('asyncio').Queue()
            await reply(f"Send queue cleared ({count} messages dropped).")

        else:
            await reply(f"Unknown command '{cmd}'. Send HELP for a list of commands.")

    async def _is_admin(self, nick, userhost):
        """The nick alone proves nothing: whoever asks must be in the channel and
        have the user@host the admin logged in with."""
        p = await self.engine.db.get_player_by_nick(nick, self.network_name)
        if not (p and p["is_admin"] and p["is_online"] and self._in_channel(nick)): return False
        host = userhost.partition("!")[2]
        return bool(host) and host == (p["userhost"] or "").partition("!")[2]

    async def _deliver_local(self, broadcasts: list):
        """
        broadcast_all  → escalate to BotManager so ALL networks get it
        broadcast_net  → only this network's channel
        broadcast_notice → NOTICE to specific nick on this network
        """
        if not broadcasts: return
        all_bc   = [b for b in broadcasts if b.scope == "all"]
        local_bc = [b for b in broadcasts if b.scope != "all"]
        if all_bc:
            if self.broadcast_callback:
                await self.broadcast_callback(all_bc)
            else:
                for b in all_bc: await self.say(b.message)
        for b in local_bc:
            if b.scope == "network" and b.network == self.network_name:
                await self.say(b.message)
            elif b.scope == "notice" and b.network == self.network_name and b.nick:
                await self.notice_nick(b.nick, b.message)


def _split(msg, max_len=400):
    chunks = []
    while len(msg) > max_len:
        cut = msg.rfind(" ", 0, max_len)
        if cut == -1: cut = max_len
        chunks.append(msg[:cut])
        msg = msg[cut:].lstrip()
    if msg: chunks.append(msg)
    return chunks
