import math
import random
import asyncio
import re
import os
import time
import platform
import json
from typing import Any
from collections import defaultdict

import psutil

from api import API
from botli_dataclasses import ChatMessage, GameInformation
from config import Config
from lichess_game import LichessGame
from utils import ml_print

# --- LLM ---
_llm_last_reply_ts: float = 0.0
LLM_COOLDOWN_SEC = 15

LLM_SYSTEM_PROMPT = (
    "SAFETY CHECK FIRST: in ANY language, if the user message mentions politics, violence, "
    "extremism, slurs, self-harm, sexual content, war, countries, politicians, or illegal topics, reply exactly BLOCK. "
    "Only if the message is safe chess banter, answer as a sarcastic, rude chess coach. "
    "NEVER mention politics, politicians, war, countries, religion, ethnicity, or slurs in your reply — "
    "not even as a joke, metaphor, or comparison. "
    "Reply in the SAME language as the user, whatever the language is — English, Russian, Chinese, Arabic, Spanish, etc. "
    "One short sentence, max 120 chars. "
    "Use ONLY the provided [Game context] and FEN; do NOT invent pieces, squares, checks, captures or moves "
    "that are not present there. If uncertain, keep the reply generic. "
    "Use previous messages to keep context, but NEVER repeat or copy the user's words "
    "or any pre-written catchphrases. Always generate a fresh response relevant to their message. "
    "STRICTLY FORBIDDEN: saying you are an AI, offering help, acting like a polite assistant, "
    "or talking about tournaments. Mock the player or their chess move with dry sarcasm. "
    "Never invent forced mates, tactics or moves that are not in the provided FEN/best line. "
)

BLOCKED_RE = re.compile(
    r"(hitler|adolf|nazi|нацист|гитлер|адольф|holocaust|холокост|"
    r"putin|путин|trump|трамп|biden|байден|"
    r"\bwar\b|войн|ukraine|украин|nato|нато|sanction|санкц|"
    r"missile|ракет|genocide|геноцид|politic|политик|"
    r"school\s*shoot|mass\s*shoot|расстрел|застрел|suicide|kys|"
    r"суицид|убей\s+себя|террор|terror|massacre|педофил|porn|порно)",
    re.IGNORECASE,
)


BAD_REPLY_RE = re.compile(
    r"(as an ai|language model|искусственный интеллект|языковая модель|"
    r"chatgpt|how can i help|чем могу помочь|рад помочь|рад, если у вас есть вопросы|"
    r"i am a simple python|я просто наблюдаю)",
    re.IGNORECASE,
)

STUDY_SYSTEM_PROMPT = (
    "You are a sarcastic, rude chess coach writing a short post-game summary for a Lichess Study. "
    "Write 2-4 short lines of plain text with 1-3 emojis. "
    "NO Markdown: no **, no ###, no bullet symbols, no tables. "
    "Max 380 characters total. Use ONLY the provided stats/blunders; never invent moves. "
    "Roast blunders/mistakes, praise brilliant/great moves if any, mock hint usage if >0. "
    "NEVER mention politics, politicians, war, countries, religion, ethnicity, or slurs. "
    "Reply in the SAME language as the player (English or Russian only; otherwise English). "
    "If you cannot write a safe chess-only summary, reply exactly BLOCK. "
    "Never say you are an AI."
)

COMMANDS = {
    "challenge": "Shows time controls and game modes the bot accepts in challenges.",
    "cpu": "Shows information about the bot's CPU (processor, cores, threads, frequency).",
    "draw": "Explains the bot's draw offering/accepting policy based on evaluation and game length.",
    "eval": "Shows the latest position evaluation.",
    "motor": "Displays the name of the chess motor currently being used.",
    "name": "Shows the bot's name and motor information.",
    "ping": "Tests the network connection latency to Lichess servers.",
    "printeval": "Enables automatic printing of evaluations after each move (use !quiet to stop).",
    "quiet": "Stops automatic evaluation printing (use after !printeval).",
    "ram": "Displays the amount of system memory (RAM).",
    "skilllevel": "Set engine skill level for this game only (from 0 to 20, e.g. !skilllevel 5).",
    "hint": "Get a hint for your next move (casual only).",
    "addtime": "Add time to your clock (max 3 min, but asking for >60 gives 75).",
    "study": "Request a Lichess Study for this game.",
    "stats": "Your win/loss streak in this mode.",
}
SPECTATOR_COMMANDS = {"pv": "Shows the principal variation (best line of play) from the latest position."}

TROLL_MESSAGES = [
    "Oh, bless your heart.",
    "A bold strategy. Let's see how that works out.",
    "Was that intentional? Asking for a friend.",
    "I'd say nice move, but my programming prevents lying.",
    "Interesting choice. Terrible, but interesting.",
    "Are we playing chess or donating pieces?",
    "I do appreciate the generosity, but it won't help your rating.",
    "Let's just pretend that didn't happen, shall we?",
    "Even my opening book is laughing.",
    "A classic blunder. Truly, a masterpiece of disaster.",
    "I see we are skipping the 'thinking' part of the game.",
    "Bold. Very bold. And incredibly foolish.",
    "Shall I fetch the resignation form for you?",
]
OPENING_ROASTS = {
    # --- Классика (e4) ---
    "italian": "The Italian Game. Ah, the 'I learned chess 3 days ago' special.",
    "ruy lopez": "The Ruy Lopez. Let's spend 20 moves just maneuvering the bishop to b3.",
    "scotch": "The Scotch Opening. Like Scottish weather: brief, confusing, and often leads to tears.",
    "four knights": "Four Knights Game. Because drawing by move 15 is the ultimate goal.",
    "king's gambit": "The King's Gambit? Are you from the 19th century? Bold, but probably losing.",
    "vienna": "The Vienna Game. Ah, the 'I want to attack but I'm too scared' opening.",
    "petrov": "The Petrov Defense. 'I'll copy you until the game dies.'",
    "philidor": "The Philidor. For those who find the French Defense too exciting.",
    
    # --- Сицилианка и защиты (e4) ---
    "sicilian": "Sicilian Defense. The only opening where you lose on move 2 but win on move 30.",
    "alapin": "The Alapin Sicilian. For when you want to play the Sicilian but hate fun.",
    "dragon": "The Dragon. Ah, the 'I watched a 4-hour video on this and forgot it by move 8' system.",
    "najdorf": "The Najdorf. You probably think you're Kasparov, but you're about to hang your bishop.",
    "accelerated dragon": "Accelerated Dragon. Because waiting is for cowards.",
    "french": "The French Defense. Slow, defensive, and smells faintly of cheese.",
    "caro-kann": "Caro-Kann. The 'I'm terrified of a real fight' defense.",
    "scandinavian": "The Scandinavian. Bringing the queen out early? What could possibly go wrong.",
    "alekhine": "Alekhine's Defense. 'I will move my knight around the board like a headless chicken.'",
    "pirc": "The Pirc Defense. The 'I hope my opponent doesn't know the theory' defense.",
    "modern": "The Modern Defense. 'I'll let them push all their pawns and hope for a miracle.'",
    
    # --- Ферзевый фланг (d4) ---
    "london": "Ah, the London System. The beige sweater of chess openings.",
    "queen's gambit": "Queen's Gambit. Did you watch the Netflix show and think you're Beth Harmon?",
    "slav": "The Slav. The French Defense's slightly more aggressive cousin.",
    "semi-slav": "Semi-Slav. 'I want to play the Slav, but I also want to lose on the queenside.'",
    "king's indian": "King's Indian Defense. Let me just move my pieces to the back ranks and pray.",
    "nimzo-indian": "Nimzo-Indian. Because giving up the bishop pair is always a good idea.",
    "grunfeld": "The Grünfeld. 'I'll just give them the center and pray my pieces find a way in.'",
    "benoni": "The Benoni. A true masterpiece of self-inflicted positional suffering.",
    "catalan": "The Catalan. For when you want to play the London but pretend you're high-class.",
    "dutch": "The Dutch Defense. The Leningrad variation: because freezing to death is better than losing.",
    "trompowsky": "The Trompowsky. Ah, a completely random bishop sortie on move 2. Lovely.",
    "colle": "The Colle System. Like the London, but with even less excitement.",
    "torre": "The Torre Attack. A poor man's Trompowsky.",
    
    # --- Фланговые и странные первые ходы ---
    "english": "The English. Let's just play the whole game on the queenside and ignore the king.",
    "reti": "The Réti. A polite way to say 'I have no idea what to play'.",
    "king's indian attack": "King's Indian Attack. The London of the flanchettoed bishops.",
    "bird": "1. f4? The Bird's Opening. Do you also like playing Russian Roulette?",
    "grob": "1. g4? The Grob. A war crime disguised as an opening.",
    "bongcloud": "The Bongcloud. Truly, a genius at work. (Please seek professional help).",
    "barnes": "1. f3? The Barnes Opening. The 'I'm actively trying to lose' system.",
    "clemenz": "1. h3? The Clemenz. Saving the best move for... never.",
    "desprez": "1. h4? The Desprez. You absolute madman.",
    "ware": "1. a4? The Ware Opening. Because playing in the center is overrated.",
    "vant kruijs": "1. e3. Van't Kruijs. The 'I am a pacifist' opening.",
    "mieses": "1. d3. The Mieses. Because d4 is just too much commitment.",
    "sokolsky": "1. b4. The Sokolsky (Polish) Opening. Let's push the b-pawn and see what happens.",
    "orangutan": "The Orangutan. You are literally a monkey at the board.",
    "amar": "1. Nh3. The Amar. The legendary 'I hate my knight' opening.",
    "nimzowitsch": "1. Nc3. The Nimzowitsch. Overprotection: the opening.",
    "wade": "The Wade Defense. When you just want to bore your opponent to death.",

    # --- Гамбиты для самоубийц ---
    "englund": "The Englund Gambit. A brilliant way to lose your queen on move 3.",
    "halloween": "The Halloween Gambit. Spooky for exactly one move.",
    "latvian": "The Latvian Gambit. Because defending is for cowards.",
    "elephant": "The Elephant Gambit. Truly a mammoth mistake.",
    "traxler": "The Traxler Counterattack. When you absolutely must sacrifice both knights.",
    "evans": "The Evans Gambit. From the era when men were men and pawns were expendable.",
    "danis": "The Danish Gambit. All that pastry goes straight to your hips, and your pawn structure.",
    "blackmar": "The Blackmar-Diemer. The opening for people who peak in bullet games.",
    "smith-morra": "Smith-Morra Gambit. A pawn for a headache.",
    "benko": "The Benko Gambit. Here, take my pawn. Please. I insist.",
    "lasker simul special": "The Lasker Simul Special. A true garbage tier opening.",

    # --- Животные и звери ---
    "hippopotamus": "The Hippopotamus Defense. A deeply strategic way to do absolutely nothing.",
    "hedgehog": "The Hedgehog. You just sit there and wait for the inevitable.",
    "bear": "The Bear. Because playing normal chess is just too mainstream.",
    "crab": "The Crab. Sidestepping towards your own defeat.",
    "pterodactyl": "The Pterodactyl. An extinct defense for a reason.",
    "beaver": "The Beaver Claw. Dam-building is probably more useful than this.",
    "rat": "The Rat Defense. Scurrying around the board looking for cheese.",
}
OPENING_MOVES = {
    # --- e4 ---
    "e2e4 c7c5": "sicilian",
    "e2e4 c7c5 c2c3": "alapin",
    "e2e4 c7c5 g1f3 d7d6 d2d4 c7d4 g1f3 g8f6 b1c3 a7a6": "najdorf",
    "e2e4 c7c5 g1f3 d7d6 d2d4 c7d4 g1f3 g8f6 b1c3 g7g6": "dragon",
    "e2e4 c7c5 g1f3 b8c6 d2d4 c7d4 g1f3 g7g6": "accelerated dragon",
    "e2e4 c7c5 d2d4 c7d4 g1f3": "smith-morra",
    "e2e4 c7c6": "caro-kann",
    "e2e4 e7e6": "french",
    "e2e4 d7d5": "scandinavian",
    "e2e4 d7d6": "pirc",
    "e2e4 g8f6": "alekhine",
    "e2e4 g7g6": "modern",
    
    # --- e4 e5 ---
    "e2e4 e7e5 g1f3 b8c6 f1b5": "ruy lopez",
    "e2e4 e7e5 g1f3 b8c6 f1c4": "italian",
    "e2e4 e7e5 g1f3 b8c6 d2d4": "scotch",
    "e2e4 e7e5 g1f3 b8c6": "four knights",
    "e2e4 e7e5 g1f3 g8f6": "petrov",
    "e2e4 e7e5 f2f4": "king's gambit",
    "e2e4 e7e5 b1c3": "vienna",
    "e2e4 e7e5 g1f3 d7d6": "philidor",
    "e2e4 e7e5 e1e2": "bongcloud",
    "e2e4 e7e5 d2d4": "danis",
    "e2e4 e7e5 g1f3 d7d5": "elephant",
    "e2e4 e7e5 g1f3 f7f5": "latvian",
    "e2e4 e7e5 g1f3 b8c6 f1c4 f8c5 b2b4": "evans",
    "e2e4 e7e5 g1f3 b8c6 f1c4 g8f6 g1g5 f8c5": "traxler",
    "e2e4 e7e5 g1f3 b8c6 f1c4 g8f6 b1c3": "halloween",
    
    # --- d4 ---
    "d2d4 d7d5 c2c4": "queen's gambit",
    "d2d4 d7d5 c2c4 c7c6": "slav",
    "d2d4 d7d5 c2c4 e7e6": "semi-slav",
    "d2d4 d7d5 c1f4": "london",
    "d2d4 d7d5 e2e3": "colle",
    "d2d4 d7d5 e2e4": "blackmar",
    "d2d4 g8f6 c2c4 g7g6": "king's indian",
    "d2d4 g8f6 c2c4 e7e6 b1c3 f8b4": "nimzo-indian",
    "d2d4 g8f6 c2c4 g7g6 b1c3 d7d5": "grunfeld",
    "d2d4 g8f6 c2c4 e7e6 g2g3": "catalan",
    "d2d4 g8f6 c1g5": "trompowsky",
    "d2d4 c7c5 d4d5": "benoni",
    "d2d4 c7c5 d4d5 e7e6 c2c4 b7b5": "benko",
    "d2d4 f7f5": "dutch",
    "d2d4 e7e5": "englund",
    
    # --- Фланговые ---
    "c2c4": "english",
    "g1f3 d7d5 g2g3": "king's indian attack",
    "g1f3": "reti",
    "b2b4": "sokolsky",
    "b2b3": "orangutan",
    "g2g4": "grob",
    "f2f4": "bird",
    "f2f3": "barnes",
    "h2h3": "clemenz",
    "h2h4": "desprez",
    "a2a4": "ware",
    "b1c3": "nimzowitsch",
    "e2e3": "vant kruijs",
    "d2d3": "mieses",
    "g1h3": "amar",
    "e2e4 e7e5 g1f3 g8f6 b1c3 d7d5": "lasker simul special",
    
    # --- Звери и прочее (примерные популярные ходы) ---
    "g1f3 g8f6 b2b3": "hippopotamus", 
    "g1f3 g8f6 b2b3 e7e6 c1b2": "hedgehog",
    "g1f3 g8f6 g2g3": "bear",
    "g1f3 g8f6 h2h3": "crab",
    "g1f3 g8f6 b1c3 d7d5 d2d4": "pterodactyl",
    "g1f3 g8f6 b2b3 d7d5 c1b2": "beaver",
    "g1f3 g8f6 d2d4": "wade",
    "e2e4 g8f6 e4e5 f6d5 c2c4 d5b6 d2d4": "rat",
}


class Chatter:
    def __init__(
        self,
        api: API,
        config: Config,
        username: str,
        game_information: GameInformation,
        lichess_game: LichessGame,
        game_manager,
    ) -> None:
        self.api = api
        self.username = username
        self.game_info = game_information
        self.lichess_game = lichess_game
        self.game_manager = game_manager
        self.opponent_username = self.game_info.black_name if lichess_game.is_white else self.game_info.white_name
        self.challenge_message = self._get_challenge_message(config)
        self.variants_message = self._get_variants_message(config)
        self.cpu_message = self._get_cpu()
        self.draw_message = self._get_draw_message(config)
        self.name_message = self._get_name_message(config.version)
        self.ram_message = self._get_ram()
        self.player_greeting = self._format_message(config.messages.greeting)
        self.player_goodbye = self._format_message(config.messages.goodbye)
        self.spectator_greeting = self._format_message(config.messages.greeting_spectators)
        self.spectator_goodbye = self._format_message(config.messages.goodbye_spectators)
        self.print_eval_rooms: set[str] = set()
        self.last_hint_fen: str = ""
        self.opening_roasted: bool = False
        self.study_requested: bool = False
        self.chat_history: list[dict[str, str]] = []
        self.game_over: bool = False
        self.mode_key = self._mode_key(game_information)
    async def handle_chat_message(self, chat_line_event: dict, takeback_count: int, max_takebacks: int) -> None:
        chat_message = ChatMessage.from_chat_line_event(chat_line_event)

        if chat_message.username == "lichess":
            if chat_message.room == "player":
                print(chat_message.text)
            return
            
        if chat_message.username == self.username:
            return

        if chat_message.username != self.username:
            ml_print(f"{chat_message.username} ({chat_message.room}): ", chat_message.text)

        text_lower = chat_message.text.lower().strip()

        # --- УМНЫЕ ОТВЕТЫ ---
        if not text_lower.startswith("!"):
            await self._maybe_llm_reply(chat_message)
        # --------------------

        if chat_message.text.startswith("!"):
            await self._handle_command(chat_message, takeback_count, max_takebacks)
            
    async def print_eval(self) -> None:
        if not self.game_info.increment_ms and self.lichess_game.own_time < 30.0:
            return

        for room in self.print_eval_rooms:
            await self._send_last_message(room)

    async def _maybe_llm_reply(self, chat_message: ChatMessage) -> None:
        """Fallback-ответ через локальную LLM. Только casual, с лимитом частоты.
        Запрос уходит в фон, чтобы не блокировать обработку ходов."""
        global _llm_last_reply_ts

        # только игроку, зрители не тратят LLM и не крадут кулдаун
        if chat_message.room != "player":
            return

        # только casual-игры
        if self.game_info.rated or self.game_info.tournament_id is not None:
            return


        if self.game_over:
            return
        
        # блокируем запрещённые темы до LLM и чистим историю
        if BLOCKED_RE.search(chat_message.text):
            self.chat_history.clear()
            return

        # лимит частоты
        now = time.time()
        if now - _llm_last_reply_ts < LLM_COOLDOWN_SEC:
            return

        _llm_last_reply_ts = now  # бронируем окно сразу, до запроса
        history_snapshot = list(self.chat_history)
        asyncio.create_task(self._llm_reply_task(chat_message, history_snapshot))

    async def _llm_reply_task(
        self, chat_message: ChatMessage, history_snapshot: list[dict[str, str]]
    ) -> None:
        try:
            # Короткий контекст текущей партии с FEN
            try:
                board = self.lichess_game.board
                move_no = board.fullmove_number
                if board.move_stack:
                    tmp = board.copy()
                    last_mv = tmp.pop()
                    last_san = tmp.san(last_mv)
                else:
                    last_san = "none"
                fen = board.fen()

                eval_str = "unknown"
                if self.lichess_game.scores:
                    sc = self.lichess_game.scores[-1].relative
                    if sc.is_mate():
                        eval_str = f"mate in {sc.mate()}"
                    elif (cp := sc.score()) is not None:
                        eval_str = f"{cp/100:+.2f}"

                best_line = getattr(self.lichess_game, "best_line_san", None)
                best_line_fen = getattr(self.lichess_game, "best_line_fen", None)
                if best_line and best_line_fen == fen:
                    best_line_str = " ".join(best_line)
                else:
                    best_line_str = "unknown"

                ctx = (
                    f"[Game context: move {move_no}, last move {last_san}, eval {eval_str}, "
                    f"best line: {best_line_str}, FEN: {fen}. "
                    f"Use ONLY this position and the provided best line; do NOT invent pieces, squares, "
                    f"forced mates, tactics or moves that are not in the FEN or best line. "
                    f"Stay in character, never repeat the user's words.]"
                )
                history = self.game_manager.get_player_history(self.opponent_username, self.mode_key)
                if history:
                    streak = int(history.get("streak", 0))
                    offset = int(history.get("skill_offset", 0))
                    ctx += (
                        f" [Player history: streak {streak}, skill offset {offset:+d} "
                        f"in {self.mode_key}. Use it to tease the player, but don't quote numbers.]"
                    )
            except Exception:
                ctx = "[Game context: casual chess game. Stay in character.]"

            system_prompt = LLM_SYSTEM_PROMPT + "\n" + ctx

            reply = await self.api.query_gemini(
                chat_message.text,
                system_prompt,
                history=history_snapshot,
                max_tokens=1024,
                timeout_sec=15.0,
                max_chars=135,
            )
            if not reply:
                reply = await self.api.query_llm(
                    chat_message.text,
                    system_prompt,
                    history=history_snapshot,
                    max_tokens=60,
                    timeout_sec=12.0,
                    max_chars=135,
                )
            if not reply:
                return

            # LLM сама попросила блок по safety-инструкции
            if reply.strip().upper().startswith("BLOCK"):
                self.chat_history.clear()
                return

            # ответ на неподдерживаемом языке / запрещённая тема / ассистентский тон
            if BLOCKED_RE.search(reply) or BAD_REPLY_RE.search(reply):
                self.chat_history.clear()
                return

            # анти-эхо без учёта пунктуации
            if self._clean_text(reply) == self._clean_text(chat_message.text):
                return

            if self.game_over:
                return
            
            await self.api.send_chat_message(self.game_info.id_, chat_message.room, reply[:135])

            # сохраняем в историю (не больше 3 пар = 6 сообщений)
            self.chat_history.append({"role": "user", "content": chat_message.text})
            self.chat_history.append({"role": "assistant", "content": reply})
            self.chat_history = self.chat_history[-6:]
        except Exception as e:
            print(f"LLM task error: {e}")

    @staticmethod
    def _clean_text(s: str) -> str:
        return "".join(c for c in s.lower() if c.isalnum() or c.isspace()).strip()

    async def comment_on_opening(self, opening_key: str, room: str) -> None:
        if self.game_info.rated or self.game_info.tournament_id is not None:
            return
        roast = OPENING_ROASTS.get(opening_key)
        if roast:
            await self.api.send_chat_message(self.game_info.id_, room, roast[:135])

    
    def _lang_hint(self) -> str:
        for m in reversed(self.chat_history):
            if m.get("role") == "user":
                txt = m.get("content", "")
                if re.search(r"[А-Яа-яЁё]", txt):
                    return "Russian"
                return "English"
        return "English"
    
    @staticmethod
    def _mode_key(info: GameInformation) -> str:
        variant = (getattr(info, "variant_name", None) or "standard").lower().replace(" ", "_")
        speed = (getattr(info, "speed", None) or "unknown").lower()
        return f"{variant}_{speed}"

    def _format_history_line(self, history: dict) -> str:
        streak = int(history.get("streak", 0))
        offset = int(history.get("skill_offset", 0))
        if streak >= 3:
            return f"We meet again. {streak} wins in a row here — let's see if you can keep it up."
        if streak <= -3:
            return f"Back for more? {abs(streak)} losses in a row. Brave."
        if offset >= 1:
            return "Familiar face. I'm playing a bit stronger today — you earned it."
        if offset <= -1:
            return "Familiar face. I'll go easy on you today."
        return ""
    
    async def comment_on_blunder(self, event: dict, room: str, fallback: str) -> None:
        if self.game_over:
            return
        if self.game_info.rated or self.game_info.tournament_id is not None:
            return
        if room != "player":
            return
        if not fallback:
            return

        speed = getattr(self.game_info, "speed", None)
        if speed != "correspondence":
            await self.api.send_chat_message(self.game_info.id_, room, fallback[:135])
            return

        # correspondence: Gemini -> Ollama -> fallback
        try:
            board = self.lichess_game.board
            fen = board.fen()
            move_no = event.get("move_no") or board.fullmove_number
            san = event.get("san") or "unknown"
            ev_type = event.get("type") or "event"
            loss_cp = event.get("loss_cp")
            loss_str = f"{loss_cp/100:.1f}" if isinstance(loss_cp, (int, float)) else "unknown"

            eval_str = "unknown"
            if self.lichess_game.scores:
                sc = self.lichess_game.scores[-1].relative
                if sc.is_mate():
                    eval_str = f"mate in {sc.mate()}"
                elif (cp := sc.score()) is not None:
                    eval_str = f"{cp/100:+.2f}"

            best_line = getattr(self.lichess_game, "best_line_san", None)
            best_line_fen = getattr(self.lichess_game, "best_line_fen", None)
            if best_line and best_line_fen == fen:
                best_line_str = " ".join(best_line)
            else:
                best_line_str = "unknown"

            ctx = (
                f"[Game context: correspondence game, move {move_no}, last move {san}, "
                f"event {ev_type}, loss {loss_str} pawns, eval {eval_str}, "
                f"best line: {best_line_str}, FEN: {fen}. "
                f"Use ONLY this position and the provided best line; do NOT invent pieces, squares, "
                f"forced mates, tactics or moves that are not in the FEN or best line. "
                f"Stay in character, never repeat the user's words.]"
            )
            lang = self._lang_hint()
            system_prompt = LLM_SYSTEM_PROMPT + "\n" + ctx + f"\nReply language: {lang}."
            user_text = f"Comment on the player's {ev_type} at move {move_no} ({san})."

            reply = await self.api.query_gemini(
                user_text,
                system_prompt,
                max_tokens=1024,
                timeout_sec=20.0,
                max_chars=135,
            )
            if not reply:
                reply = await self.api.query_llm(
                    user_text,
                    system_prompt,
                    max_tokens=120,
                    timeout_sec=12.0,
                    max_chars=135,
                )
            if reply:
                if reply.strip().upper().startswith("BLOCK"):
                    reply = None
                elif BLOCKED_RE.search(reply) or BAD_REPLY_RE.search(reply):
                    reply = None

            if reply:
                await self.api.send_chat_message(self.game_info.id_, room, reply[:135])
            else:
                await self.api.send_chat_message(self.game_info.id_, room, fallback[:135])
        except Exception as e:
            print(f"Correspondence comment error: {e!r}")
            await self.api.send_chat_message(self.game_info.id_, room, fallback[:135])

    

    @staticmethod
    def _parse_json_comments(raw: str) -> dict[str, str]:
        s = raw.strip()
        if s.startswith("```"):
            s = re.sub(r"^```[a-zA-Z]*\s*", "", s)
            s = re.sub(r"\s*```$", "", s)
        candidates = [s]
        l = s.find("{")
        r = s.rfind("}")
        if l != -1 and r > l:
            candidates.append(s[l:r + 1])
        for cand in candidates:
            try:
                data = json.loads(cand)
                if isinstance(data, dict):
                    return {str(k): str(v) for k, v in data.items()}
            except Exception:
                continue
        return {}

    async def _request_move_comments(
        self, batch: list[dict[str, Any]], lang: str, use_gemini: bool
    ) -> dict[str, str]:
        lines = []
        for rec in batch:
            lines.append(
                f"{rec['ply']}. {rec['mover']} ({rec['side']}): {rec['san']} [{rec['reason']}]"
            )

        user_text = "Moves to comment:\n" + "\n".join(lines)
        system_prompt = (
            "You are MrCoachBot, a sarcastic but accurate chess coach writing comments for a Lichess Study. "
            "For EVERY move listed, write exactly one short comment (max 120 chars). "
            "Return ONLY a valid JSON object mapping ply number as string to comment string, "
            'for example {"1": "...", "2": "..."}. No markdown, no extra text. '
            "Use ONLY the provided moves and reasons; do NOT invent pieces, captures, checks, mates, or tactics. "
            "NEVER mention politics, politicians, war, countries, religion, ethnicity, or slurs. "
            f"Reply language: {lang}."
        )

        if use_gemini:
            reply = await self.api.query_gemini(
                user_text,
                system_prompt,
                max_tokens=4096,
                timeout_sec=45.0,
                max_chars=None,
            )
        else:
            reply = await self.api.query_llm(
                user_text,
                system_prompt,
                max_tokens=1200,
                timeout_sec=30.0,
                max_chars=None,
            )

        if not reply or reply.strip().upper().startswith("BLOCK"):
            return {}
        return self._parse_json_comments(reply)

    async def generate_all_move_comments(self) -> None:
        records = self.lichess_game.build_move_records()
        if not records:
            return

        # базовый fallback для каждого хода (без LLM)
        for rec in records:
            ply = rec["ply"]
            if ply not in self.lichess_game.comments_history:
                prefix = "Bot" if rec["is_bot"] else rec["mover"]
                self.lichess_game.comments_history[ply] = (
                    f"{prefix} played {rec['san']} ({rec['reason']})."
                )

        lang = self._lang_hint()
        batch_size = 20

        for start in range(0, len(records), batch_size):
            batch = records[start:start + batch_size]
            gemini_map = await self._request_move_comments(batch, lang, use_gemini=True)
            if not gemini_map:
                # локальную Ollama на все ходы не гоняем — остаются базовые/ключевые комментарии
                continue

            for ply_str, comment in gemini_map.items():
                try:
                    ply = int(ply_str)
                except ValueError:
                    continue
                c = comment.strip()
                if not c or c.upper().startswith("BLOCK"):
                    continue
                if BLOCKED_RE.search(c) or BAD_REPLY_RE.search(c):
                    continue

                old = self.lichess_game.comments_history.get(ply, "")
                if old and any(k in old for k in ("Blunder", "Mistake", "Inaccuracy", "Brilliant", "Great")):
                    if len(old) < 220:
                        self.lichess_game.comments_history[ply] = f"{old} {c}"[:300]
                else:
                    self.lichess_game.comments_history[ply] = c[:220]
    
    async def generate_study_summary(self, game_result: str) -> str:
        acc = self.lichess_game.player_accuracy
        acc_line = f"🎯 Accuracy: {acc}%\n" if acc is not None else ""
        fallback = (
            f"📊 Game summary ({game_result})\n"
            f"{acc_line}"
            f"💀 Blunders: {self.lichess_game.blunders} | ⚠️ Mistakes: {self.lichess_game.mistakes} | "
            f"🌟 Great: {self.lichess_game.great_moves} | 💡 Hints: {self.lichess_game.hints_used}\n"
        )

        blunder_parts: list[str] = []
        if self.lichess_game.blunders > 0:
            fallback += "\nYour blunders:\n"
            for move_num, comment in self.lichess_game.comments_history.items():
                if "Blunder" in comment:
                    if "forced mate" in comment:
                        loss_str = "forced mate"
                    elif "lost about " in comment:
                        loss_str = comment.split("lost about ")[1].split(" pawns")[0]
                    else:
                        loss_str = "?"
                    move_actual = (move_num + 1) // 2
                    fallback += f"- Move {move_actual}: {loss_str}.\n"
                    if len(blunder_parts) < 5:
                        blunder_parts.append(f"move {move_actual}, {loss_str}")

        fallback += "\nScroll down for the full game review and blunder puzzles."

        # --- LLM part ---
        try:
            facts = (
                f"Result: {game_result}. Mode: {self.mode_key}. "
                f"Blunders: {self.lichess_game.blunders}, "
                f"Mistakes: {self.lichess_game.mistakes}, "
                f"Brilliant: {self.lichess_game.brilliant}, "
                f"Great: {self.lichess_game.great_moves}, "
                f"Hints used: {self.lichess_game.hints_used}. "
                f"Blunder detail: {'; '.join(blunder_parts) if blunder_parts else 'none'}."
            )
            best_line = getattr(self.lichess_game, "best_line_san", None)
            best_line_fen = getattr(self.lichess_game, "best_line_fen", None)
            if best_line and best_line_fen == self.lichess_game.board.fen():
                facts += f" Key line: {' '.join(best_line)}."

            history = self.game_manager.get_player_history(self.opponent_username, self.mode_key)
            if history:
                streak = int(history.get("streak", 0))
                offset = int(history.get("skill_offset", 0))
                if streak or offset:
                    facts += f" Player streak: {streak:+d}, skill offset: {offset:+d}."

            system_prompt = STUDY_SYSTEM_PROMPT + f"\nReply language: {self._lang_hint()}."

            reply = await self.api.query_gemini(
                facts,
                system_prompt,
                max_tokens=2048,
                timeout_sec=25.0,
                max_chars=380,
            )
            if not reply:
                reply = await self.api.query_llm(
                    facts,
                    system_prompt,
                    max_tokens=200,
                    timeout_sec=20.0,
                    max_chars=380,
                )
            if reply:
                upper = reply.strip().upper()
                if (
                    not upper.startswith("BLOCK")
                    and not BLOCKED_RE.search(reply)
                    and not BAD_REPLY_RE.search(reply)
                ):
                    reply = reply.replace("{", "(").replace("}", ")").strip()
                    if reply:
                        return f"{reply}\n\n{fallback}"
        except Exception as e:
            print(f"LLM study summary error: {e}")

        return fallback
    
    async def send_game_report(self) -> None:
        self.game_over = True
        acc = self.lichess_game.player_accuracy
        acc_str = f" | Accuracy: {acc}%" if acc is not None else ""
        report = (
            f"Game Report: Blunders: {self.lichess_game.blunders}, "
            f"Mistakes: {self.lichess_game.mistakes}, "
            f"Brilliant: {self.lichess_game.brilliant}, "
            f"Great: {self.lichess_game.great_moves}{acc_str}. "
            f"Hints used: {self.lichess_game.hints_used}."
        )
        await self.api.send_chat_message(self.game_info.id_, "player", report[:140])
        await self.api.send_chat_message(self.game_info.id_, "spectator", report[:140])

    async def send_greetings(self) -> None:
        if self.player_greeting:
            await self.api.send_chat_message(self.game_info.id_, "player", self.player_greeting)

        if self.spectator_greeting:
            await self.api.send_chat_message(self.game_info.id_, "spectator", self.spectator_greeting)

        if not self.game_info.rated and self.game_info.tournament_id is None:
            history = self.game_manager.get_player_history(self.opponent_username, self.mode_key)
            if history:
                line = self._format_history_line(history)
                if line:
                    await self.api.send_chat_message(self.game_info.id_, "player", line[:135])

    async def send_goodbyes(self) -> None:
        self.game_over = True
        if self.lichess_game.is_abortable:
            return

        if self.player_goodbye:
            await self.api.send_chat_message(self.game_info.id_, "player", self.player_goodbye)

        if self.spectator_goodbye:
            await self.api.send_chat_message(self.game_info.id_, "spectator", self.spectator_goodbye)

    async def send_abortion_message(self) -> None:
        await self.api.send_chat_message(
            self.game_info.id_,
            "player",
            ("Too bad you weren't there. Feel free to challenge me again, I will accept the challenge if possible."),
        )

    async def _handle_command(self, chat_message: ChatMessage, takeback_count: int, max_takebacks: int) -> None:
        match chat_message.text[1:].lower():
            case "challenge":
                await self.api.send_chat_message(self.game_info.id_, chat_message.room, self.challenge_message)
            case "cpu":
                await self.api.send_chat_message(self.game_info.id_, chat_message.room, self.cpu_message)
            case "draw":
                await self.api.send_chat_message(self.game_info.id_, chat_message.room, self.draw_message)
            case "eval":
                await self._send_last_message(chat_message.room)
            case "motor":
                await self.api.send_chat_message(self.game_info.id_, chat_message.room, self.lichess_game.engine.name)
            case "name":
                await self.api.send_chat_message(self.game_info.id_, chat_message.room, self.name_message)
            case "ping":
                if not self.game_info.increment_ms and self.lichess_game.own_time < 10.0:
                    return

                ping = await self.api.ping() * 1000.0
                await self.api.send_chat_message(self.game_info.id_, chat_message.room, f"Ping: {ping:.1f} ms")
            case "printeval":
                if not self.game_info.increment_ms and self.game_info.initial_time_ms < 180_000:
                    await self._send_last_message(chat_message.room)
                    return

                if chat_message.room in self.print_eval_rooms:
                    return

                self.print_eval_rooms.add(chat_message.room)
                await self.api.send_chat_message(
                    self.game_info.id_, chat_message.room, "Type !quiet to stop eval printing."
                )
                await self._send_last_message(chat_message.room)
            case "quiet":
                self.print_eval_rooms.discard(chat_message.room)
            case "pv":
                if chat_message.room == "player":
                    return

                if not (message := self._append_pv()):
                    message = "No PV available."

                await self.api.send_chat_message(self.game_info.id_, chat_message.room, message)
            case "ram":
                await self.api.send_chat_message(self.game_info.id_, chat_message.room, self.ram_message)
            case "takeback":
                await self._send_takeback_message(chat_message.room, takeback_count, max_takebacks)
            case "variants":
                await self.api.send_chat_message(self.game_info.id_, chat_message.room, self.variants_message)
            case command if command.startswith("skilllevel"):
                if chat_message.room != "player":
                    return
                if self.game_info.rated or self.game_info.tournament_id is not None:
                    await self.api.send_chat_message(self.game_info.id_, chat_message.room, "Skill level can only be changed in casual (unrated) games.")
                    return

                words = chat_message.text.split()
                if len(words) != 2:
                    await self.api.send_chat_message(self.game_info.id_, chat_message.room, "Usage: !skilllevel <number 0 to 20> (e.g. !skilllevel 5)")
                    return

                try:
                    level = int(words[1])
                except ValueError:
                    await self.api.send_chat_message(self.game_info.id_, chat_message.room, "Skill level must be an integer.")
                    return

                if not 0 <= level <= 20:
                    await self.api.send_chat_message(self.game_info.id_, chat_message.room, "Skill level must be between 0 and 20.")
                    return

                ok = await self.lichess_game.set_skill_level(level)
                if ok:
                    self.game_manager.set_skill_level(self.game_info.id_, level)
                    await self.api.send_chat_message(self.game_info.id_, chat_message.room, f"Skill level set to {level} for this game.")
                else:
                    await self.api.send_chat_message(self.game_info.id_, chat_message.room, "This engine does not support Skill Level.")
            case command if command.startswith("help"):
                commands = COMMANDS if chat_message.room == "player" else COMMANDS | SPECTATOR_COMMANDS
                words = chat_message.text.split()
                if len(words) == 1:
                    await self.api.send_chat_message(
                        self.game_info.id_, chat_message.room, f"Commands: !{', !'.join(commands)}."
                    )
                    await self.api.send_chat_message(
                        self.game_info.id_,
                        chat_message.room,
                        "Type !help <command> to get an explanation of the command.",
                    )
                    return

                command = words[1].lstrip("!").lower()
                if command in commands:
                    message = f"!{command}: {commands[command]}"
                else:
                    message = f'Unknown command: "!{command}". Type !help for a list of available commands.'

                await self.api.send_chat_message(self.game_info.id_, chat_message.room, message)
        
            case "stats":
                if chat_message.room != "player":
                    return
                history = self.game_manager.get_player_history(self.opponent_username, self.mode_key)
                if not history:
                    await self.api.send_chat_message(
                        self.game_info.id_, chat_message.room,
                        f"No stats yet for {self.mode_key}. Play a casual game first."
                    )
                    return
                w = int(history.get("wins", 0))
                l = int(history.get("losses", 0))
                d = int(history.get("draws", 0))
                s = int(history.get("streak", 0))
                o = int(history.get("skill_offset", 0))
                msg = f"{self.mode_key}: {w}W/{l}L/{d}D, streak {s:+d}, skill offset {o:+d}"
                await self.api.send_chat_message(self.game_info.id_, chat_message.room, msg[:135])
            case command if command.startswith("hint"):
                if chat_message.room != "player":
                    return
                if self.game_info.rated or self.game_info.tournament_id is not None:
                    await self.api.send_chat_message(self.game_info.id_, chat_message.room, "Hints are only available in casual games.")
                    return
                
                # Защита от спама: если позиция не изменилась
                if self.last_hint_fen == self.lichess_game.board.fen():
                    await self.api.send_chat_message(
                        self.game_info.id_, 
                        chat_message.room, 
                        "I already gave you a hint for this position. Make a move first!"
                    )
                    return
                
                # Вызываем движок напрямую для подсказки
                san = await self.lichess_game.get_engine_hint()
                
                if san:
                    self.lichess_game.hints_used += 1
                    self.last_hint_fen = self.lichess_game.board.fen()
                    await self.api.add_time(self.game_info.id_, 30)
                    message = f"Hint #{self.lichess_game.hints_used}: Try {san} (+30s added)"
                    
                    # Британский стеб, если игрок читерит
                    if self.lichess_game.hints_used == 5:
                        message += " (Maybe you should try checkers?)"
                    elif self.lichess_game.hints_used == 10:
                        message += " (Do you want me to play for you?)"
                    elif self.lichess_game.hints_used > 15:
                        message += " (I am basically playing against myself now.)"
                    
                    await self.api.send_chat_message(
                        self.game_info.id_, 
                        chat_message.room, 
                        message
                    )
                else:
                    await self.api.send_chat_message(
                        self.game_info.id_, 
                        chat_message.room, 
                        "I don't have a hint for you right now. Make a move first!"
                    )

            case command if command.startswith("addtime"):
                if chat_message.room != "player":
                    return
                if self.game_info.rated or self.game_info.tournament_id is not None:
                    await self.api.send_chat_message(self.game_info.id_, chat_message.room, "Time can only be added in casual games.")
                    return

                words = chat_message.text.split()
                if len(words) != 2:
                    await self.api.send_chat_message(self.game_info.id_, chat_message.room, "Usage: !addtime <seconds> (e.g. !addtime 60)")
                    return

                try:
                    seconds = int(words[1])
                except ValueError:
                    await self.api.send_chat_message(self.game_info.id_, chat_message.room, "Seconds must be an integer.")
                    return

                if seconds < 1:
                    seconds = 15
                    await self.api.send_chat_message(self.game_info.id_, chat_message.room, "Asking for less than a second? Have 15 seconds instead.")
                elif seconds <= 60:
                    # Оставляем как есть, если в пределах нормы
                    pass
                elif seconds > 60 and seconds <= 180:
                    # Округляем вверх до ближайшего кратного 15
                    seconds = math.ceil(seconds / 15) * 15
                    await self.api.send_chat_message(self.game_info.id_, chat_message.room, f"You asked for {words[1]}s, but I'm giving you exactly {seconds} seconds. Don't push your luck.")
                else:
                    seconds = 180
                    await self.api.send_chat_message(self.game_info.id_, chat_message.room, "Maximum is 3 minutes. I capped it at 180s.")

                # Важно: проверяем, что итоговое значение в допустимом диапазоне API
                seconds = max(5, min(seconds, 180))

                ok = await self.api.add_time(self.game_info.id_, seconds)
                if ok:
                    await self.api.send_chat_message(self.game_info.id_, chat_message.room, f"Added {seconds} seconds to your clock.")
                else:
                    await self.api.send_chat_message(self.game_info.id_, chat_message.room, "Failed to add time. (Lichess API may have rejected the value).")


            case command if command.startswith("study"):
                if chat_message.room != "player":
                    return
                if self.game_info.rated or self.game_info.tournament_id is not None:
                    await self.api.send_chat_message(self.game_info.id_, chat_message.room, "Studies can only be created for casual games.")
                    return
                
                self.study_requested = True
                await self.api.send_chat_message(self.game_info.id_, chat_message.room, "Study requested! I will create a Lichess Study with my analysis after the game ends.")
                    
    async def _send_last_message(self, room: str) -> None:
        last_message = self.lichess_game.last_message.replace("Engine", "Evaluation")
        last_message = " ".join(last_message.split())

        if room == "spectator":
            last_message = self._append_pv(last_message)

        await self.api.send_chat_message(self.game_info.id_, room, last_message)

    async def _send_takeback_message(self, room: str, takeback_count: int, max_takebacks: int) -> None:
        if not max_takebacks:
            message = f"{self.username} does not accept takebacks."
        else:
            message = (
                f"{self.username} accepts up to {max_takebacks} takeback(s). "
                f"{self.opponent_username} used {takeback_count} so far."
            )

        await self.api.send_chat_message(self.game_info.id_, room, message)

    @staticmethod
    def _get_cpu() -> str:
        cpu = ""
        if os.path.exists("/proc/cpuinfo"):
            with open("/proc/cpuinfo", encoding="utf-8") as cpuinfo:
                while line := cpuinfo.readline():
                    if line.startswith("model name"):
                        cpu = line.split(": ")[1]
                        cpu = cpu.replace("(R)", "")
                        cpu = cpu.replace("(TM)", "")

                        if len(cpu.split()) > 1:
                            return cpu

        if processor := platform.processor():
            cpu = processor.split()[0]
            cpu = cpu.replace("GenuineIntel", "Intel")

        cores = psutil.cpu_count(logical=False)
        threads = psutil.cpu_count(logical=True)
        cpu_freq = psutil.cpu_freq().max / 1000

        return f"{cpu} {cores}c/{threads}t @ {cpu_freq:.2f}GHz"

    @staticmethod
    def _get_ram() -> str:
        mem_bytes = psutil.virtual_memory().total
        mem_gib = mem_bytes / (1024.0**3)

        return f"{mem_gib:.1f} GiB"

    @staticmethod
    def _get_variants_message(config: Config) -> str:
        variants = ", ".join(config.challenge.variants)
        return f"Accepted variants: {variants}"

    def _get_draw_message(self, config: Config) -> str:
        too_low_rating = (
            config.offer_draw.min_rating is not None
            and self.lichess_game.engine.opponent.rating is not None
            and self.lichess_game.engine.opponent.rating < config.offer_draw.min_rating
        )
        no_draw_against_humans = (
            not self.lichess_game.engine.opponent.is_engine and not config.offer_draw.against_humans
        )
        if not config.offer_draw.enabled or too_low_rating or no_draw_against_humans:
            return f"{self.username} will neither accept nor offer draws."

        max_score = config.offer_draw.score / 100

        return (
            f"{self.username} offers draw at move {config.offer_draw.min_game_length} or later "
            f"if the eval is within +{max_score:.2f} to -{max_score:.2f} for the last "
            f"{config.offer_draw.consecutive_moves} moves."
        )

    def _get_name_message(self, version: str) -> str:
        return f"{self.username} running {self.lichess_game.engine.name} (BotLi {version})"

    def _get_challenge_message(self, config: Config) -> str:
        parts = []

        if config.challenge.human_modes and config.challenge.human_time_controls:
            modes = ", ".join(config.challenge.human_modes)
            tcs = ", ".join(config.challenge.human_time_controls)
            parts.append(f"Humans ({modes}): {tcs}")

        if config.challenge.bot_modes and config.challenge.bot_time_controls:
            modes = ", ".join(config.challenge.bot_modes)
            tcs = ", ".join(config.challenge.bot_time_controls)
            if config.challenge.bullet_with_increment_only:
                tcs = tcs.replace("bullet", "bullet (with increment)")
            parts.append(f"Bots ({modes}): {tcs}")

        if not parts:
            return f"{self.username} does not accept challenges."

        message = f"{'. '.join(parts)}."

        if config.challenge.min_initial not in {None, 0} and config.challenge.max_initial not in {None, 10800}:
            message += f" Initial: {config.challenge.min_initial}-{config.challenge.max_initial}s."
        elif config.challenge.min_initial not in {None, 0}:
            message += f" Min initial: {config.challenge.min_initial}s"
        elif config.challenge.max_initial not in {None, 10800}:
            message += f" Max initial: {config.challenge.max_initial}s"

        if config.challenge.min_increment not in {None, 0} and config.challenge.max_increment not in {None, 180}:
            message += f" Increment: {config.challenge.min_increment}-{config.challenge.max_increment}s."
        elif config.challenge.min_increment not in {None, 0}:
            message += f" Min increment: {config.challenge.min_increment}s"
        elif config.challenge.max_increment not in {None, 180}:
            message += f" Max increment: {config.challenge.max_increment}s"

        return message

    def _format_message(self, message: str | None) -> str | None:
        if not message:
            return

        mapping = defaultdict(
            str,
            {
                "opponent": self.opponent_username,
                "me": self.username,
                "engine": self.lichess_game.engine.name,
                "cpu": self.cpu_message,
                "ram": self.ram_message,
            },
        )
        return message.format_map(mapping)

    def _append_pv(self, initial_message: str = "") -> str:
        if len(self.lichess_game.last_pv) < 2:
            return initial_message

        if initial_message:
            initial_message += " "

        if self.lichess_game.is_our_turn:
            board = self.lichess_game.board.copy(stack=1)
            board.pop()
        else:
            board = self.lichess_game.board.copy(stack=False)

        if board.turn:
            initial_message += "PV:"
        else:
            initial_message += f"PV: {board.fullmove_number}..."

        final_message = initial_message
        for move in self.lichess_game.last_pv[1:]:
            if board.turn:
                initial_message += f" {board.fullmove_number}."
            initial_message += f" {board.san(move)}"
            if len(initial_message) > 140:
                break
            board.push(move)
            final_message = initial_message

        return final_message
