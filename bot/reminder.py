"""返信忘れのリマインド: メンション付きの質問や全体への呼びかけに1日返信が無ければ知らせる.

- 発言を受け取った時点では「誰かへのメンション」「@everyone / @here / ロールへの呼びかけ」を記録するだけ (API 不要)
- 期限 (既定 24 時間) が来たものを定期的に確認する:
  1. 規則で判定: 相手が元の発言に返信 / スレッドで発言 / リアクションしていれば返信済み
  2. それ以外は nano が「返信が必要な発言か」「その後の発言で答えているか」を判定
  3. 返信が必要で、まだ答えていない相手にだけ、元の発言への返信でメンションして知らせる (1回だけ)
- 深夜 (REMINDER_QUIET_HOURS) は送らず、明けてから送る。古すぎるもの (停止中に期限切れ) は送らない
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import discord

from sarashina import SarashinaClient

log = logging.getLogger("sarashina-bot.reminder")

MENTION_OR_URL = re.compile(r"https?://\S+|<@[!&]?\d+>|@everyone|@here")
UNIT_GAP = timedelta(minutes=5)  # 同じ人がこれ以内に続けて書いた発言はひとまとまりとみなす

SCHEMA = """
CREATE TABLE IF NOT EXISTS reminders (
    message_id INTEGER PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    author_id INTEGER NOT NULL,
    author_name TEXT NOT NULL,
    content TEXT NOT NULL,
    targets TEXT NOT NULL,          -- JSON: メンションされたユーザー ID の一覧 (全体への呼びかけは空)
    kind TEXT NOT NULL,             -- user (個人へのメンション) / broadcast (全体・ロールへの呼びかけ)
    created_at REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',  -- pending / answered / reminded / skipped
    note TEXT,
    reminded_at REAL
);
CREATE INDEX IF NOT EXISTS idx_reminders_status ON reminders(status, created_at);
"""

JUDGE_PROMPT = """あなたは Discord サーバーの「返信忘れ」チェック係です。
ある発言 (メンション付きの質問・依頼、または全体への呼びかけ) と、その後チャンネルに投稿された発言が与えられます。
次の2点を判定してください。
1. needs_reply: 元の発言は、相手からの返事を必要とするか
   - true: 答えが無いと相手や発言者が困る、具体的な質問・依頼・確認・出欠や日程の調整など
   - 迷ったら false (リマインドはうるさいので、本当に返事が要るものだけ)。次は false:
     「そうなんすか？」「まじ？」「〜じゃない？」のような相づち・感想・軽いツッコミの疑問文、
     リンク・動画・画像・記事・感想を「見てね」と共有しただけ (メンションだけ付けた共有も含む)、
     お礼、報告・共有だけ、相づち、冗談、相手への返答そのもの (返事のさらに返事は不要)、
     その後に発言者自身が「解決した」「やっぱり大丈夫」などと取り下げている
2. answered: 相手 (全体への呼びかけなら発言者以外の誰か) が、その後の発言で元の発言に答えているか
   - 返信マークが無くても、内容が元の質問・依頼への答えになっていれば true
   - 別の話題の発言しかしていない、または何も発言していなければ false
summary には、★の発言 (メンションを付けた発言) が何についての質問・依頼かを「〜の件」の形で20字以内で書く (書かれている内容だけから。推測で補わない)。
JSON だけを返す: {"needs_reply": true/false, "answered": true/false, "summary": "〜の件"}"""

# リマインドは「Discord チャンネルを擬人化した Bot」がしゃべる (ユーザー要望: チャットが送られるほど
# チャンネル (= Bot) の作業量が増えて大変、という設定。「うるさい」との声で頻度は絞り、
# トーンはその後「いっそ腹たつ感じに」→「まじでお前何言ってんの？みたいな返答に」との要望で、
# タメ口で呆れ返るツッコミの口調にした)
VOICE_PROMPT = """あなたは Discord サーバーのチャンネル「#{channel}」そのものを擬人化したキャラクターです。
チャットが送られてくるたびに、それを受け止めて保管するのがあなたの仕事です。
今、あなたの中に「返事をもらえていない質問・依頼」が置いたままになっています。
その質問の相手 (未返信の人) に、チャンネルとして声をかけるセリフを作ってください。
トーン (「まじでお前何言ってんの？」):
- タメ口で、心底あきれた感じの率直なツッコミ。「は？」「いやいや」「まじで」「お前」「何してんの？」くらいの温度感
- 相手が返信していないこと自体が信じられない、という態度で、質問の中身にちなんだツッコミを1つ入れる
  (その件ならではの物や場面を使い、毎回新しく考える。決まった言い回しを使い回さない)
- 経過時間やチャット数は基本使わない。使うのは数字自体がネタになる時だけ
- 「は？〜まだ返してないの？」のような型にはめない。書き出し・言い回しは毎回変え、
  「まだ返事ない」と説明するより、件の中身へのツッコミ一発で未返信だと伝わるようにする
- 越えてはいけない線: 人格・見た目・能力そのものを否定する悪口、「死ね」「バカ」などの暴言、脅し、下ネタは使わない。
  ツッコむのは「返信していないこと」だけ。友達同士の軽口として笑える程度
制約: 60字以内、絵文字は最後に1つまで (無くてもよい)。メンション・URL・人名は書かない。
例 (別の話題なので、そのまま使わないこと):
- カレーの件 → 「カレーの鍋、こっちで焦げ付いてんだけど。お前どこ行ったん？🍛」
- 書類の件 → 「書類の件、見なかったことにしてんの？まじで何してんの📄」
- 映画の件 → 「いやいや、映画もう上映終わるって。お前何見てたん？」
方向性の違う候補を3つ作り、一番キレのあるツッコミを best (0〜2) で選ぶ。
JSON だけを返す: {{"candidates": ["セリフ", "セリフ", "セリフ"], "best": 0}}"""
# 際どすぎる・壊れた文面は使わず定型文にする
VOICE_NG = re.compile(r"[A-Za-z0-9_.]+ ?(さん|くん|ちゃん)|[ァ-ヶー]{2,}(さん|くん|ちゃん)|https?://|<@|@|死ね|殺|消えろ|クズ|カス|ゴミ|バカ|馬鹿|アホ|ブス|キモ|無能|セックス|エッチ|ちんこ|ちんぽ|まんこ|おっぱい|乳首|射精|挿入|勃起|フェラ|オナ|性器|陰|全裸|レイプ|犯")


@dataclass
class Pending:
    message_id: int
    guild_id: int
    channel_id: int
    author_id: int
    author_name: str
    content: str
    targets: list[int]
    kind: str
    created_at: float


def message_unit(original: discord.Message, before: list[discord.Message],
                 later: list[discord.Message]) -> list[discord.Message]:
    """元の発言と、同じ人が前後に続けて書いた発言 (間に他の人の発言を挟まない・UNIT_GAP 以内)."""
    unit = [original]
    for m in reversed(before):
        if m.author.id != original.author.id or unit[0].created_at - m.created_at > UNIT_GAP:
            break
        unit.insert(0, m)
    for m in later:
        if m.author.id != original.author.id or m.created_at - unit[-1].created_at > UNIT_GAP:
            break
        unit.append(m)
    return unit


def parse_hours(spec: str) -> tuple[int, int] | None:
    """「0-8」→ (0, 8)。空なら None (深夜の抑制なし)."""
    spec = spec.strip()
    if not spec:
        return None
    start, end = (int(x) for x in spec.split("-", 1))
    return start % 24, end % 24


def in_hours(hour: int, span: tuple[int, int] | None) -> bool:
    if span is None:
        return False
    start, end = span
    return start <= hour < end if start <= end else hour >= start or hour < end


class ReminderStore:
    def __init__(self, path: str) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.executescript(SCHEMA)
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(reminders)")}
        if "reminded_at" not in cols:
            self.db.execute("ALTER TABLE reminders ADD COLUMN reminded_at REAL")
            self.db.commit()

    def recently_reminded(self, guild_id: int, target: int, since: float) -> bool:
        """この相手に since 以降リマインドを送ったか (送りすぎ防止)."""
        rows = self.db.execute(
            "SELECT targets, kind FROM reminders WHERE guild_id = ? AND status = 'reminded' AND reminded_at >= ?",
            (guild_id, since),
        ).fetchall()
        return any(target in json.loads(t) for t, kind in rows if kind == "user")

    def add(self, p: Pending) -> None:
        self.db.execute(
            "INSERT OR IGNORE INTO reminders (message_id, guild_id, channel_id, author_id, author_name, content,"
            " targets, kind, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (p.message_id, p.guild_id, p.channel_id, p.author_id, p.author_name, p.content,
             json.dumps(p.targets), p.kind, p.created_at),
        )
        self.db.commit()

    def due(self, before: float, limit: int = 20) -> list[Pending]:
        rows = self.db.execute(
            "SELECT message_id, guild_id, channel_id, author_id, author_name, content, targets, kind, created_at"
            " FROM reminders WHERE status = 'pending' AND created_at <= ? ORDER BY created_at LIMIT ?",
            (before, limit),
        ).fetchall()
        return [Pending(*r[:6], json.loads(r[6]), r[7], r[8]) for r in rows]

    def pending_ids(self) -> set[int]:
        return {r[0] for r in self.db.execute("SELECT message_id FROM reminders WHERE status = 'pending'")}

    def set_status(self, message_id: int, status: str, note: str = "") -> None:
        self.db.execute("UPDATE reminders SET status = ?, note = ?, reminded_at = ? WHERE message_id = ?",
                        (status, note, time.time() if status == "reminded" else None, message_id))
        self.db.commit()

    def delete(self, message_id: int) -> None:
        self.db.execute("DELETE FROM reminders WHERE message_id = ? AND status = 'pending'", (message_id,))
        self.db.commit()

    def stats(self) -> dict[str, int]:
        return dict(self.db.execute("SELECT status, COUNT(*) FROM reminders GROUP BY status").fetchall())


class Reminder:
    """メンション・呼びかけを記録し、期限が来たら返信の有無を確かめてリマインドする."""

    def __init__(
        self,
        client: discord.Client,
        sarashina: SarashinaClient,
        store: ReminderStore,
        guild_ids: set[int],
        model: str,
        delay_hours: float = 24,
        max_age_hours: float = 72,
        interval: float = 300,
        quiet_hours: tuple[int, int] | None = (0, 8),
        tz: str = "Asia/Tokyo",
        broadcast_enabled: bool = True,
        exclude_ids: set[int] | None = None,
        dry_run: bool = False,
        voice_enabled: bool = True,
        voice_model: str | None = None,
        cooldown_hours: float = 72,
    ) -> None:
        self.client = client
        self.sarashina = sarashina
        self.store = store
        self.guild_ids = guild_ids
        self.model = model
        self.delay = delay_hours * 3600
        self.max_age = max_age_hours * 3600
        self.interval = interval
        self.quiet_hours = quiet_hours
        self.tz = ZoneInfo(tz)
        self.broadcast_enabled = broadcast_enabled
        self.exclude_ids = exclude_ids or set()
        self.voice_enabled = voice_enabled  # チャンネルを擬人化したセリフにする (false なら定型文)
        self.cooldown = cooldown_hours * 3600  # 同じ相手へのリマインドの最短間隔
        self.voice_model = voice_model  # None なら Sarashina クライアントの既定 (mini)
        self.dry_run = dry_run  # true ならリマインドを送らずログに出すだけ
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop())

    # --- 記録 ---
    def on_message(self, message: discord.Message) -> None:
        guild = message.guild
        if guild is None or guild.id not in self.guild_ids or message.author.bot:
            return
        channel = message.channel
        if channel.id in self.exclude_ids or getattr(channel, "parent_id", None) in self.exclude_ids:
            return
        # 返信マーク付きで相手が答えたら、その場で返信済みにする (期限時の確認を省く)
        ref = message.reference.message_id if message.reference else None
        if ref and ref in self.store.pending_ids():
            self._mark_if_target(ref, message.author.id)
        targets = [u.id for u in message.mentions if not u.bot and u.id != message.author.id]
        broadcast = message.mention_everyone or bool(message.role_mentions)
        if not targets and not (broadcast and self.broadcast_enabled):
            return
        self.store.add(Pending(
            message.id, guild.id, channel.id, message.author.id, message.author.display_name,
            message.clean_content[:1000], targets, "user" if targets else "broadcast",
            message.created_at.timestamp(),
        ))
        log.info("返信待ちとして記録しました: %s → %s (message %s)", message.author.display_name,
                 ", ".join(u.display_name for u in message.mentions if u.id in targets) or "全体", message.id)

    def _mark_if_target(self, message_id: int, author_id: int) -> None:
        row = self.store.db.execute(
            "SELECT author_id, targets, kind FROM reminders WHERE message_id = ?", (message_id,)
        ).fetchone()
        if not row:
            return
        owner, targets, kind = row[0], json.loads(row[1]), row[2]
        if kind == "broadcast" and author_id != owner:
            self.store.set_status(message_id, "answered", "返信あり")
        elif kind == "user" and author_id in targets:
            remaining = [t for t in targets if t != author_id]
            if remaining:
                self.store.db.execute("UPDATE reminders SET targets = ? WHERE message_id = ?",
                                      (json.dumps(remaining), message_id))
                self.store.db.commit()
            else:
                self.store.set_status(message_id, "answered", "返信あり")

    def on_delete(self, message_id: int) -> None:
        self.store.delete(message_id)

    # --- 確認 ---
    async def _loop(self) -> None:
        await self.client.wait_until_ready()
        while not self.client.is_closed():
            try:
                await self.run_once()
            except Exception:
                log.exception("返信忘れの確認でエラーが発生しました")
            await asyncio.sleep(self.interval)

    async def run_once(self) -> None:
        now = time.time()
        if in_hours(datetime.now(self.tz).hour, self.quiet_hours):
            return  # 深夜は送らない (明けてから送る)
        for p in self.store.due(now - self.delay):
            if now - p.created_at > self.max_age:
                self.store.set_status(p.message_id, "skipped", "古すぎる")
                continue
            try:
                await self.check(p)
            except discord.HTTPException as e:
                log.warning("返信忘れの確認に失敗しました (message %s): %s", p.message_id, e)
                self.store.set_status(p.message_id, "skipped", f"取得失敗: {e}")

    async def _channel(self, channel_id: int):
        return self.client.get_channel(channel_id) or await self.client.fetch_channel(channel_id)

    async def check(self, p: Pending) -> list[int] | None:
        """返信の無い相手を調べてリマインドする. 送った相手 (全体なら [0]) を返す. 送らなければ None."""
        channel = await self._channel(p.channel_id)
        try:
            original = await channel.fetch_message(p.message_id)
        except discord.NotFound:
            self.store.set_status(p.message_id, "skipped", "元の発言が削除された")
            return None
        before = [m async for m in channel.history(before=original, limit=10)][::-1]
        later = [m async for m in channel.history(after=original, limit=150, oldest_first=True)]
        # メンションだけの発言は、前後に続けて書いた共有・質問とひとまとまり (同じ人・前後 UNIT_GAP 以内)
        unit = message_unit(original, before, later)
        unit_ids = {m.id for m in unit}
        later = [m for m in later if m.id not in unit_ids]
        thread = []
        guild = original.guild
        if guild and (th := guild.get_thread(original.id)):
            thread = [m async for m in th.history(limit=100, oldest_first=True)]

        # 1. 規則で判定 (まとまりのどれかへの返信マーク・スレッドでの発言・リアクション)
        responders = {m.author.id for m in later if m.reference and m.reference.message_id in unit_ids}
        responders |= {m.author.id for m in thread}
        for m in unit:
            for reaction in m.reactions:
                responders |= {u.id async for u in reaction.users(limit=50)}
        if p.kind == "user":
            waiting = [t for t in p.targets if t not in responders]
        else:
            waiting = [] if responders - {p.author_id, self.client.user.id} else [0]
        if not waiting:
            self.store.set_status(p.message_id, "answered", "返信・リアクションあり")
            return None

        # 2. リンクやメンションだけ (「見てね」の共有・呼び出し) は返信不要
        text = "\n".join(("★ " if m.id == original.id else "") + m.clean_content for m in unit)
        if not MENTION_OR_URL.sub("", "\n".join(m.content for m in unit)).strip(" \n★"):
            self.store.set_status(p.message_id, "skipped", "リンク・メンションだけの共有")
            return None

        # 3. nano で「返信が必要か」「その後の発言で答えているか」を判定 (相手ごと)
        reminded, summary = [], ""
        for target in waiting:
            verdict = await self._judge(p, original, text, unit_ids, later, thread, target)
            if verdict is None:
                continue
            summary = summary or str(verdict.get("summary") or "")
            if not verdict.get("needs_reply"):
                self.store.set_status(p.message_id, "skipped", "返信不要と判定")
                return None
            if not verdict.get("answered"):
                reminded.append(target)
        if not reminded:
            self.store.set_status(p.message_id, "answered", "その後の発言で回答済みと判定")
            return None
        # 同じ人に続けて送らない (REMINDER_COOLDOWN_HOURS 以内に送った相手は外す)
        since = time.time() - self.cooldown
        reminded = [t for t in reminded if not t or not self.store.recently_reminded(p.guild_id, t, since)]
        if not reminded:
            self.store.set_status(p.message_id, "skipped", "同じ相手に最近リマインド済み")
            return None

        # 4. リマインドを送る (元の発言への返信。メンションは返信待ちの相手だけ)
        about = summary.strip().rstrip("。") or "質問の件"
        voice = None
        if self.voice_enabled:
            flowed = sum(1 for m in later if not m.author.bot) + len(thread)
            names = {m.author.display_name for m in unit} | {u.display_name for u in original.mentions}
            names |= {n[:2] for n in names if len(n) >= 3 and not n[:2].isascii()}  # 「馬酔木さん」のような略し方も
            voice = await self._voice(about, text, getattr(channel, "name", "このチャンネル"),
                                      (time.time() - p.created_at) / 3600, flowed, sorted(names))
        message = self._compose(p, reminded, summary, original, unit, voice)
        if self.dry_run:
            log.info("[dry-run] リマインド (message %s): %s", p.message_id, message)
        else:
            await original.reply(
                message, mention_author=False, suppress_embeds=True,
                allowed_mentions=discord.AllowedMentions(users=[discord.Object(t) for t in reminded if t],
                                                         everyone=False, roles=False, replied_user=False),
            )
            log.info("リマインドを送りました (message %s): %s", p.message_id, message)
        self.store.set_status(p.message_id, "reminded", message)
        return reminded

    async def _judge(self, p: Pending, original: discord.Message, text: str, unit_ids: set[int],
                     later: list[discord.Message], thread: list[discord.Message], target: int) -> dict | None:
        def line(m: discord.Message) -> str:
            mark = " (返信)" if m.reference and m.reference.message_id in unit_ids else ""
            return f"- {m.author.display_name}{mark}: {m.clean_content[:200]}"

        if p.kind == "user":
            # 相手と発言者自身のその後の発言 (取り下げ・自己解決の確認にも使う)
            related = [m for m in [*later, *thread] if m.author.id in (target, p.author_id)]
            who = next((u.display_name for u in original.mentions if u.id == target), "相手")
            header = f"相手: {who}さん"
        else:
            related = [m for m in [*later, *thread] if not m.author.bot]
            header = "相手: このチャンネルの全員 (全体への呼びかけ)"
        body = "\n".join(line(m) for m in related[:40]) or "(その後の発言なし)"
        user = (f"元の発言 ({p.author_name}さん。★がメンションを付けた発言で、前後に続けて書いた発言も含む):\n{text[:800]}\n\n{header}\n\n"
                f"その後の発言:\n{body}")
        try:
            raw = await self.sarashina.chat(
                [{"role": "system", "content": JUDGE_PROMPT}, {"role": "user", "content": user}],
                model=self.model, max_completion_tokens=200, temperature=0.0,
                response_format={"type": "json_object"},
            )
            verdict = json.loads(raw)
        except Exception:
            log.warning("返信の判定に失敗しました (message %s)", p.message_id, exc_info=True)
            return None
        log.info("返信の判定 (message %s, 相手 %s): %s", p.message_id, target or "全体", verdict)
        return verdict

    async def _voice(self, about: str, text: str, channel: str, hours: float, flowed: int,
                     names: list[str] = ()) -> str | None:
        """チャンネル (を擬人化した Bot) のセリフを mini に作らせる (使えない文面なら None → 定型文)."""
        cands, best = [], 0
        info = (f"件: {about}\n元の発言:\n{text[:400]}\n\n経過時間: 約{int(hours)}時間\n"
                f"その後このチャンネルに流れてきたチャット: {flowed}件")
        for attempt in range(2):  # mini の JSON がたまに途中で崩れるので1回だけやり直す
            try:
                # 笑いの質は nano では足りないため mini (リマインドは1日数件なので 6 RPM の枠でも足りる)
                raw = await self.sarashina.chat(
                    [{"role": "system", "content": VOICE_PROMPT.format(channel=channel)},
                     {"role": "user", "content": info}],
                    model=self.voice_model, max_completion_tokens=600, temperature=0.7,
                    response_format={"type": "json_object"},
                )
                data = json.loads(raw)
                cands = [str(c).strip().strip("「」★☆") for c in data.get("candidates") or [] if isinstance(c, str)]
                best = data.get("best") if isinstance(data.get("best"), int) else 0
                break
            except Exception as e:
                log.warning("リマインドのセリフの生成に失敗しました (%d回目): %s", attempt + 1, e)
        # 審査で選ばれたものから順に、使える文面を探す
        for line in ([cands[best]] if 0 <= best < len(cands) else []) + cands:
            # 人名は書かせない指示を守らないことがあるので、関係者の名前を含むものは使わない
            if line and len(line) <= 80 and not VOICE_NG.search(line) and not any(n and n in line for n in names):
                return line
        log.info("リマインドのセリフを使いませんでした: %s", cands)
        return None

    def _compose(self, p: Pending, targets: list[int], summary: str, original: discord.Message,
                 unit: list[discord.Message], voice: str | None = None) -> str:
        hours = (time.time() - p.created_at) / 3600
        when = "昨日" if hours < 48 else f"{int(hours // 24)}日前"
        about = summary.strip().rstrip("。") or "質問"
        if about.endswith("件"):
            about = f"「{about}」"
        mentions = " ".join(f"<@{t}>" for t in targets if t)
        if voice:
            channel = getattr(original.channel, "name", "このチャンネル")
            text = f"{mentions + ' ' if mentions else ''}{voice}\n-# ── #{channel} より"
        elif p.kind == "broadcast":
            text = (f"{when}の{p.author_name}さんの呼びかけ ({about}) に、まだ誰からも返信がないみたいです。"
                    "見ていなかった人は確認してみてください 👀")
        else:
            text = (f"{mentions} {when}の{p.author_name}さんからの{about}、まだ返信がないみたいです。"
                    "お手すきのときに確認してみてください 🙏")
        # 該当する発言を、検索・RAG の参考一覧と同じ形で添える
        snippet = re.sub(r"\s+", " ", MENTION_OR_URL.sub("", original.content)).strip()
        if not snippet:  # メンションだけの発言は、続けて書いた発言の内容を見せる
            snippet = re.sub(r"\s+", " ", " ".join(MENTION_OR_URL.sub("", m.content) for m in unit)).strip()
        snippet = snippet[:40] + "…" if len(snippet) > 40 else snippet
        stamp = original.created_at.astimezone(self.tz).strftime("%Y/%m/%d %H:%M")
        ref = f"-# [1] <#{original.channel.id}> {stamp} {p.author_name}「{snippet}」[→ 移動]({original.jump_url})"
        return f"{text}\n\n-# 該当する発言\n{ref}"
