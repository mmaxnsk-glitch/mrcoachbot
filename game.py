import asyncio
import random
from typing import Any

from api import API
from botli_dataclasses import GameInformation
from chatter import Chatter, TROLL_MESSAGES, OPENING_MOVES
from config import Config
from lichess_game import LichessGame


class Game:
    def __init__(
        self,
        api: API,
        config: Config,
        username: str,
        game_id: str,
        game_manager,
        skill_level: int | None = None,
    ) -> None:
        self.api = api
        self.config = config
        self.username = username
        self.game_id = game_id
        self.game_manager = game_manager
        self.skill_level = skill_level

        self.takeback_count = 0
        self.was_aborted = False
        self.ejected_tournament: str | None = None

        self.move_task: asyncio.Task[None] | None = None
        self.abortion_task: asyncio.Task[None] | None = None

    async def run(self) -> None:
        game_stream_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._task = asyncio.create_task(self.api.get_game_stream(self.game_id, game_stream_queue))
        info = GameInformation.from_game_full_event(await game_stream_queue.get())
        lichess_game = await LichessGame.acreate(
            self.api, self.config, self.username, info, skill_level=self.skill_level
        )
        chatter = Chatter(
            self.api, self.config, self.username, info, lichess_game, self.game_manager
        )

        self._print_game_information(info)

        if info.state["status"] != "started":
            self._print_result_message(info.state, lichess_game, info)
            await chatter.send_goodbyes()
            await lichess_game.close()
            return

        await chatter.send_greetings()

        if lichess_game.is_our_turn:
            await self._make_move(lichess_game, chatter)
        else:
            await lichess_game.start_pondering()

        max_takebacks = 0 if info.opponent_is_bot else self.config.challenge.max_takebacks
        if info.tournament_id is None:
            abortion_seconds = 30 if info.opponent_is_bot else 60
            self.abortion_task = asyncio.create_task(self._abortion_task(lichess_game, chatter, abortion_seconds))

        while event := await game_stream_queue.get():
            match event["type"]:
                case "chatLine":
                    await chatter.handle_chat_message(event, self.takeback_count, max_takebacks)
                    continue
                case "opponentGone":
                    if not self.move_task and event.get("claimWinInSeconds") == 0:
                        if lichess_game.has_insufficient_material:
                            await self.api.claim_draw(self.game_id)
                        else:
                            await self.api.claim_victory(self.game_id)
                    continue
                case "gameFull":
                    event = event["state"]

            if event.get("wtakeback") or event.get("btakeback"):
                if self.takeback_count >= max_takebacks:
                    await self.api.handle_takeback(self.game_id, False)
                    continue

                if await self.api.handle_takeback(self.game_id, True):
                    if self.move_task:
                        self.move_task.cancel()
                        self.move_task = None
                    await lichess_game.takeback()
                    self.takeback_count += 1
                continue

            if not chatter.opening_roasted and len(lichess_game.board.move_stack) >= 4:
                # Получаем строку из ходов (например, "e2e4 c7c5")
                moves_str = " ".join(m.uci() for m in lichess_game.board.move_stack)
                
                # Ищем совпадение в нашем словаре
                for move_seq, opening_key in sorted(OPENING_MOVES.items(), key=lambda x: len(x[0]), reverse=True):
                    if moves_str.startswith(move_seq):
                        if not info.rated and info.tournament_id is None:
                            await chatter.comment_on_opening(opening_key, "player")
                        chatter.opening_roasted = True
                        break
                    
            has_updated = lichess_game.update(event)

            if event["status"] != "started":
                if self.move_task:
                    self.move_task.cancel()

                self._print_result_message(event, lichess_game, info)
                await chatter.send_game_report()
                
                # --- СОЗДАНИЕ STUDY ---
                if chatter.study_requested:
                    # Определяем результат партии для PGN
                    if event.get("winner") == "white":
                        game_result = "1-0"
                    elif event.get("winner") == "black":
                        game_result = "0-1"
                    else:
                        game_result = "1/2-1/2"
                        
                    pgn = lichess_game.get_pgn(game_result)
                    opponent_name = info.black_name if lichess_game.is_white else info.white_name
                    
                    report_str = f"B:{lichess_game.blunders}, M:{lichess_game.mistakes}, Gr:{lichess_game.great_moves}"
                    study_name = f"Coach Review: {self.username} vs {opponent_name} ({report_str})"
                    
                    # 🔥 СОЗДАЕМ КРАСИВЫЙ ТЕКСТОВЫЙ ОТЧЕТ
                    summary_text = (
                        f"📊 GAME SUMMARY\n"
                        f"━━━━━━━━━━━━━━━━━━━━\n\n"
                        f"🏆 Result: {game_result}\n\n"
                        f"📈 YOUR PERFORMANCE:\n"
                        f"   💀 Blunders: {lichess_game.blunders}\n"
                        f"   ⚠️ Mistakes: {lichess_game.mistakes}\n"
                        f"   🌟 Great Moves: {lichess_game.great_moves}\n"
                        f"   💡 Hints Used: {lichess_game.hints_used}\n\n"
                    )
                    
                    # Добавляем список зевков, если они были
                    if lichess_game.blunders > 0:
                        summary_text += "**Your Blunders:**\n"
                        for move_num, comment in lichess_game.comments_history.items():
                            if "Blunder" in comment:
                                loss_str = comment.split("lost about ")[1].split(" pawns")[0] if "lost about" in comment else "?"
                                summary_text += f"- Move {(move_num + 1) // 2}: You lost {loss_str} pawns.\n"
                    
                    summary_text += "\n*Scroll down to see the full game analysis and solve your blunder puzzles!*"

                    # 🔥 ПЕРЕДАЕМ 4 АРГУМЕНТА (включая summary_text)
                    study_url = await self.api.create_study(
                        study_name, 
                        pgn, 
                        lichess_game.puzzles_fens, 
                        summary_text
                    )
                    
                    if study_url:
                        # Отправляем ТОЛЬКО в личку через твинка
                        await self.api.send_pm_via_twink(
                            opponent_name, 
                            f"GG! Here is your study with my coaching notes: {study_url}"
                        )
                    else:
                        print("❌ Не удалось создать студию для игрока.")
                # ----------------------
                await chatter.send_goodbyes()
                break

            if has_updated:
                self.move_task = asyncio.create_task(self._make_move(lichess_game, chatter))

        if self.abortion_task:
            self.abortion_task.cancel()
        await lichess_game.close()

    async def _make_move(self, lichess_game: LichessGame, chatter: Chatter) -> None:
        lichess_move = await lichess_game.make_move()
        
        # --- АВТОМАТИЧЕСКИЙ ТРЕНЕР + БРИТАНСКИЙ ТРОЛЛЬ ---
        if not lichess_game.game_info.rated and lichess_game.game_info.tournament_id is None:
            message_to_send = ""
            
            # 1. Реакция на зевок (Blunder/Mistake)
            if lichess_game.coach_message:
                message_to_send = lichess_game.coach_message
                if ("Blunder" in message_to_send or "Mistake" in message_to_send) and random.random() < 0.5:
                    message_to_send += f" {random.choice(TROLL_MESSAGES)}"
            
            # 2. Реакция на шах
            elif lichess_game.board.is_check() and random.random() < 0.2:
                message_to_send = f"Check. {random.choice(TROLL_MESSAGES)}"

            if message_to_send:
                await self.api.send_chat_message(self.game_id, "player", message_to_send)
        # -------------------------------------------------
        
        if lichess_move.resign:
            await self.api.resign_game(self.game_id)
        else:
            await self.api.send_move(self.game_id, lichess_move.uci_move, lichess_move.offer_draw)
            await chatter.print_eval()
        self.move_task = None
        
    async def _abortion_task(self, lichess_game: LichessGame, chatter: Chatter, abortion_seconds: int) -> None:
        await asyncio.sleep(abortion_seconds)

        if not lichess_game.is_our_turn and lichess_game.is_abortable:
            print("Aborting game ...")
            await self.api.abort_game(self.game_id)
            await chatter.send_abortion_message()

        self.abortion_task = None

    @staticmethod
    def _print_game_information(info: GameInformation) -> None:
        opponents_str = f"{info.white_str}   -   {info.black_str}"
        message = " • ".join([info.id_str, opponents_str, info.tc_format, info.rated_str, info.variant_str])

        print(f"\n{message}\n{128 * '‾'}")

    def _print_result_message(
        self, game_state: dict[str, Any], lichess_game: LichessGame, info: GameInformation
    ) -> None:
        if winner := game_state.get("winner"):
            if winner == "white":
                message = f"{info.white_name} won"
                loser = info.black_name
                white_result = "1"
                black_result = "0"
            else:
                message = f"{info.black_name} won"
                loser = info.white_name
                white_result = "0"
                black_result = "1"

            match game_state["status"]:
                case "mate":
                    message += " by checkmate!"
                case "outoftime":
                    message += f"! {loser} ran out of time."
                case "resign":
                    message += f"! {loser} resigned."
                case "variantEnd":
                    message += " by variant rules!"
                case "timeout":
                    message += f"! {loser} timed out."
                case "noStart":
                    if loser == self.username:
                        self.ejected_tournament = info.tournament_id
                    message += f"! {loser} has not started the game."
        else:
            white_result = "½"
            black_result = "½"

            match game_state["status"]:
                case "draw":
                    if lichess_game.board.is_fifty_moves():
                        message = "Game drawn by 50-move rule."
                    elif lichess_game.board.is_repetition():
                        message = "Game drawn by threefold repetition."
                    elif lichess_game.board.is_insufficient_material():
                        message = "Game drawn due to insufficient material."
                    elif lichess_game.board.is_variant_draw():
                        message = "Game drawn by variant rules."
                    else:
                        message = "Game drawn by agreement."
                case "stalemate":
                    message = "Game drawn by stalemate."
                case "outoftime":
                    out_of_time_player = info.black_name if game_state["wtime"] else info.white_name
                    message = f"Game drawn. {out_of_time_player} ran out of time."
                case "insufficientMaterialClaim":
                    message = "Game drawn due to insufficient material claim."
                case "timeout":
                    message = "Game drawn. One player left the game."
                case _:
                    self.was_aborted = True
                    message = "Game aborted."

                    white_result = "X"
                    black_result = "X"

        opponents_str = f"{info.white_str} {white_result} - {black_result} {info.black_str}"
        message = " • ".join([info.id_str, opponents_str, message])

        print(f"{message}\n{128 * '‾'}")
