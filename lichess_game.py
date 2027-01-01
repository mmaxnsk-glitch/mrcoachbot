import chess.pgn
import itertools
import random
import math
import struct
import time
import asyncio
from collections.abc import Awaitable, Callable, Iterable
from itertools import islice
from operator import itemgetter
from typing import Any, Literal

import chess
import chess.engine
import chess.gaviota
import chess.polyglot
import chess.syzygy
from chess.variant import find_variant

from api import API
from botli_dataclasses import (
    BookSettings,
    GameInformation,
    GaviotaResult,
    LichessMove,
    MoveResponse,
    MoveSource,
    SyzygyResult,
)
from config import Config
from configs import EngineConfig, SyzygyConfig
from engine import Engine
from enums import Variant


class LichessGame:
    def __init__(
        self,
        api: API,
        config: Config,
        username: str,
        game_info: GameInformation,
        board: chess.Board,
        syzygy_config: SyzygyConfig,
        engine_key: str,
        engine: Engine,
    ) -> None:
        self.api = api
        self.config = config
        self.game_info = game_info
        self.board = board
        self.syzygy_config = syzygy_config
        self.white_time: float = self.game_info.state["wtime"] / 1000
        self.black_time: float = self.game_info.state["btime"] / 1000
        self.white_offered_draw: bool = False
        self.black_offered_draw: bool = False
        self.increment = self.game_info.increment_ms / 1000
        self.is_white = self.game_info.white_name == username
        self.book_settings = self._get_book_settings()
        self.syzygy_tablebase = self._get_syzygy_tablebase()
        self.gaviota_tablebase = self._get_gaviota_tablebase()
        self.move_sources = self._get_move_sources()

        self.opening_explorer_counter = 0
        self.out_of_opening_explorer_counter = 0
        self.cloud_counter = 0
        self.out_of_cloud_counter = 0
        self.chessdb_counter = 0
        self.out_of_chessdb_counter = 0
        self.move_overhead = self._get_move_overhead(config.engines[engine_key])
        self.engine = engine
        self.scores: list[chess.engine.PovScore] = []
        self.last_message = "No eval available yet."
        self.last_pv: list[chess.Move] = []
        self.skill_level: int | None = None
        self.coach_message: str | None = None
        self.last_coach_event: dict | None = None

        self.blunders = 0
        self.mistakes = 0
        self.brilliant = 0
        self.great_moves = 0
        self.hints_used = 0
        self.comments_history: dict[int, str] = {}
        self.puzzles_fens: list[str] = []
        self.score_after_bot_cp: int | None = None   # bot's perspective, before player's move
        self.best_reply: chess.Move | None = None
        self.best_reply_score: int | None = None     # player's perspective, after best_reply
        self.second_reply: chess.Move | None = None
        self.second_reply_score: int | None = None   # player's perspective, after 2nd best
        self.best_line_san: list[str] | None = None
        self.best_line_fen: str | None = None
    @classmethod
    async def acreate(
        cls, api: API, config: Config, username: str, game_info: GameInformation,
        skill_level: int | None = None, streak_adjust: int = 0,
    ) -> "LichessGame":
        board = cls._get_board(game_info)
        is_white = game_info.white_name == username
        engine_key = cls._get_engine_key(config, board, is_white, game_info)
        syzygy_config = cls._get_syzygy_config(config, board)
        engine = await Engine.from_config(
            config.engines[engine_key],
            syzygy_config,
            game_info.black_opponent if is_white else game_info.white_opponent,
        )

        # --- АВТОМАТИЧЕСКИЙ ПОДБОР УРОВНЯ ---
        if skill_level is None and not game_info.rated and game_info.tournament_id is None:
            opponent = game_info.black_opponent if is_white else game_info.white_opponent
            opp_rating = opponent.rating
            
            if opp_rating is not None:
                is_provisional = getattr(opponent, "provisional", False)
                base_rating = opp_rating + 200 if is_provisional else opp_rating
                
                speed = game_info.speed
                if speed == "bullet":
                    tc_penalty = 300
                elif speed == "blitz":
                    tc_penalty = 150
                else:
                    tc_penalty = 0
                
                platform_leeway = 250
                effective_rating = max(0, base_rating - tc_penalty - platform_leeway)
                
                if effective_rating < 800: skill_level = 0
                elif effective_rating < 1000: skill_level = 2
                elif effective_rating < 1200: skill_level = 4
                elif effective_rating < 1400: skill_level = 6
                elif effective_rating < 1600: skill_level = 8
                elif effective_rating < 1800: skill_level = 10
                elif effective_rating < 2000: skill_level = 12
                elif effective_rating < 2200: skill_level = 14
                elif effective_rating < 2400: skill_level = 16
                elif effective_rating < 2600: skill_level = 18
                else: skill_level = 19

                if streak_adjust:
                    skill_level = max(0, min(20, skill_level + streak_adjust))
                    print(f"Streak adjust: {streak_adjust:+d} -> final skill {skill_level}")

                prov_str = " (Prov)" if is_provisional else ""
                print(f"Auto-skill: {speed.capitalize()} game. Lichess {opp_rating}{prov_str} -> Effective Elo: {effective_rating} -> Skill Level {skill_level}")

        instance = cls(api, config, username, game_info, board, syzygy_config, engine_key, engine)
        if skill_level is not None:
            await instance.set_skill_level(skill_level)
        return instance
        
    @staticmethod
    def _get_board(game_info: GameInformation) -> chess.Board:
        if game_info.variant in {Variant.CHESS960, Variant.FROM_POSITION}:
            board = chess.Board(game_info.initial_fen, chess960=True)
        else:
            variant = find_variant(game_info.variant_name)
            board = variant()

        for uci_move in game_info.state["moves"].split():
            board.push_uci(uci_move)

        return board

    @staticmethod
    def _get_engine_key(config: Config, board: chess.Board, is_white: bool, game_info: GameInformation) -> str:
        suffixes: list[str] = []
        if game_info.tournament_id is not None:
            suffixes.append("tournament")
        suffixes.extend(
            (
                "human" if game_info.opponent_is_human else "bot",
                "white" if is_white else "black",
                "rated" if game_info.rated else "casual",
            )
        )

        def check_engine_key(base_name: str) -> str | None:
            for i in range(len(suffixes), -1, -1):
                for p in itertools.permutations(suffixes, i):
                    key = f"{base_name}_{'_'.join(p)}" if p else base_name
                    if key in config.engines:
                        return key

        if board.uci_variant == "chess":
            if game_info.variant == Variant.CHESS960:
                if key := check_engine_key("chess960"):
                    return key

            else:
                if key := check_engine_key(game_info.tc_str):
                    return key

                if key := check_engine_key(game_info.speed):
                    return key

        else:
            for alias in map(str.lower, board.aliases):
                if key := check_engine_key(alias):
                    return key

            if key := check_engine_key("variants"):
                return key

        if key := check_engine_key("standard"):
            return key

        raise RuntimeError(f'No suitable engine for "{board.uci_variant}" configured.')

    @classmethod
    def _get_syzygy_config(cls, config: Config, board: chess.Board) -> SyzygyConfig:
        match board.uci_variant:
            case "chess":
                return config.syzygy["standard"]
            case "antichess":
                return config.syzygy["antichess"]
            case "atomic":
                return config.syzygy["atomic"]
            case _:
                return SyzygyConfig(False, [], 0, False)

    async def set_skill_level(self, level: int) -> bool:
        """Меняет Skill Level только для этого экземпляра игры."""
        ok = await self.engine.set_uci_option("Skill Level", level)
        if ok:
            self.skill_level = level
        return ok

    async def get_engine_hint(self) -> str | None:
        """Запрашивает у движка быстрый анализ текущей позиции для подсказки."""
        # Даем движку 0.5 секунды на расчет
        limit = chess.engine.Limit(time=0.5)
        result = await self.engine.engine.play(self.board, limit, info=chess.engine.INFO_ALL)
        if result.move and result.info.get("pv"):
            return self.board.san(result.move)
        return None

    def _detect_sacrifice(self, info: chess.engine.InfoDict, player_color: bool) -> bool:
        """True if player's move left material hanging (bot's best reply captures ≥3 pts) but eval still ok for player."""
        pv = info.get("pv") or []
        if not pv:
            return False
        bot_best = pv[0]
        if not self.board.is_capture(bot_best):
            return False
        captured = self.board.piece_at(bot_best.to_square)
        if not captured or captured.color != player_color:
            return False
        values = {chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3, chess.ROOK: 5, chess.QUEEN: 9}
        if values.get(captured.piece_type, 0) < 3:
            return False
        sc = info.get("score")
        if sc is None:
            return False
        player_cp = sc.pov(player_color).score(mate_score=10000)
        if player_cp is None:
            return False
        return player_cp >= -100

    async def _analyze_position_for_player(self) -> None:
        """After bot's move: multipv=2 analysis for player's best replies."""
        try:
            player_color = chess.BLACK if self.is_white else chess.WHITE
            bot_color = chess.WHITE if self.is_white else chess.BLACK
            analysis = await self.engine.engine.analyse(
                self.board, chess.engine.Limit(time=0.15), multipv=2
            )
            if not isinstance(analysis, list):
                analysis = [analysis] if analysis else []
            if analysis:
                first = analysis[0]
                pv = first.get("pv") or []
                self.best_reply = pv[0] if pv else None
                sc = first.get("score")
                self.best_reply_score = sc.pov(player_color).score(mate_score=10000) if sc else None
                self.score_after_bot_cp = sc.pov(bot_color).score(mate_score=10000) if sc else None
            else:
                self.best_reply = None
                self.best_reply_score = None
                self.score_after_bot_cp = None
            if len(analysis) >= 2:
                second = analysis[1]
                pv2 = second.get("pv") or []
                self.second_reply = pv2[0] if pv2 else None
                sc2 = second.get("score")
                self.second_reply_score = sc2.pov(player_color).score(mate_score=10000) if sc2 else None
            else:
                self.second_reply = None
                self.second_reply_score = None
            # сохраняем PV лучшей линии в SAN (первые 4 хода)
            self.best_line_san = None
            if analysis:
                pv_moves = analysis[0].get("pv") or []
                if pv_moves:
                    try:
                        tmp_board = self.board.copy()
                        san_list = []
                        for mv in pv_moves[:4]:
                            if mv not in tmp_board.legal_moves:
                                break
                            san_list.append(tmp_board.san(mv))
                            tmp_board.push(mv)
                        if san_list:
                            self.best_line_san = san_list
                            self.best_line_fen = self.board.fen()
                    except Exception:
                        self.best_line_san = None
                        self.best_line_fen = None
        except Exception as e:
            print(f"Player analysis error: {e}")
            self.best_reply = None
            self.best_reply_score = None
            self.second_reply = None
            self.second_reply_score = None
            self.score_after_bot_cp = None
            self.best_line_san = None
            self.best_line_fen = None
    
    @property
    def player_accuracy(self) -> float | None:
        """Примерная точность игрока % по разницам оценок между анализами бота.
        Использует win% формулу Lichess: 50 + 50*(2/(1+exp(-0.00368208*cp)) - 1),
        затем accuracy = 103.1668*exp(-0.04354*delta) - 3.1669 (clamp 0..100)."""
        if len(self.scores) < 2:
            return None

        accuracies: list[float] = []
        for prev_score, curr_score in zip(self.scores, self.scores[1:]):
            prev_cp = prev_score.relative.score(mate_score=10000)
            curr_cp = curr_score.relative.score(mate_score=10000)
            if prev_cp is None or curr_cp is None:
                continue

            # win% с точки зрения бота (relative = перспектива бота)
            win_bot_before = 50.0 + 50.0 * (2.0 / (1.0 + math.exp(-0.00368208 * prev_cp)) - 1.0)
            win_bot_after = 50.0 + 50.0 * (2.0 / (1.0 + math.exp(-0.00368208 * curr_cp)) - 1.0)

            # для игрока дельта = насколько ухудшилась его позиция (инвертировано)
            delta = max(0.0, win_bot_after - win_bot_before)

            accuracy = 103.1668 * math.exp(-0.04354 * delta) - 3.1669
            accuracy = max(0.0, min(100.0, accuracy))
            accuracies.append(accuracy)

        if not accuracies:
            return None
        return round(sum(accuracies) / len(accuracies), 1)
    
    async def make_move(self) -> LichessMove:
        self.coach_message = None
        self.last_coach_event = None

        use_books_and_bases = self.skill_level is None or self.skill_level > 10

        if use_books_and_bases:
            for move_source in self.move_sources:
                if move_response := await move_source():
                    self.board.push(move_response.move)
                    await self.engine.start_pondering(self.board)

                    print(f"{move_response.public_message} {move_response.private_message}".strip())
                    self.last_message = move_response.public_message
                    self.last_pv = move_response.pv
                    # book/cloud/egtb move: no deep multipv analysis
                    self.best_reply = None
                    self.best_reply_score = None
                    self.second_reply = None
                    self.second_reply_score = None
                    self.score_after_bot_cp = None
                    self.best_line_san = None
                    self.best_line_fen = None
                    return LichessMove(
                        move_response.move.uci(),
                        self._offer_draw(move_response.trusted_eval, move_response.is_draw),
                        self._resign(move_response.trusted_eval, move_response.is_lost),
                    )

        move, info = await self.engine.make_move(self.board, *self.engine_times, self.skill_level)

        # --- ЛОГИКА ТРЕНЕРА ---
        if "score" in info:
            new_score = info["score"].relative
            if self.scores:
                prev_cp = self.score_after_bot_cp
                if prev_cp is None:
                    prev_score = self.scores[-1].relative
                    prev_cp = prev_score.score(mate_score=10000) if prev_score else 0
                new_cp = new_score.score(mate_score=10000) if new_score else 0
                loss = new_cp - prev_cp

                player_color = chess.BLACK if self.is_white else chess.WHITE
                player_move = self.board.peek() if self.board.move_stack else None

                was_best = (
                    player_move is not None
                    and self.best_reply is not None
                    and player_move == self.best_reply
                )
                gap_best_second = None
                if self.best_reply_score is not None and self.second_reply_score is not None:
                    gap_best_second = self.best_reply_score - self.second_reply_score
                challenging = (
                    self.best_reply_score is not None
                    and -300 <= self.best_reply_score <= 300
                )
                was_sacrifice = self._detect_sacrifice(info, player_color)
                prev_decided = prev_cp is not None and abs(prev_cp) >= 1500


                if prev_decided:
                    # position was already decided (≥15 pawns) — skip coach spam
                    ev_type = None
                elif loss >= 300:
                    if loss >= 2000:
                        self.coach_message = (
                            f"Move {self.board.fullmove_number}: Blunder! That's practically a forced mate — you're completely lost."
                        )
                    else:
                        self.coach_message = (
                            f"Move {self.board.fullmove_number}: Blunder! You lost about {loss/100:.1f} pawns."
                        )
                    self.blunders += 1
                    temp_board = self.board.copy()
                    if temp_board.move_stack:
                        temp_board.pop()
                    self.puzzles_fens.append(temp_board.fen())
                    ev_type = "blunder"
                elif loss >= 150:
                    self.coach_message = f"Move {self.board.fullmove_number}: Mistake. You lost about {loss/100:.1f} pawns."
                    self.mistakes += 1
                    ev_type = "mistake"
                elif loss >= 50:
                    self.coach_message = f"Move {self.board.fullmove_number}: Inaccuracy. You lost about {loss/100:.1f} pawns."
                    ev_type = "inaccuracy"
                elif was_best and was_sacrifice and challenging:
                    self.coach_message = f"Move {self.board.fullmove_number}: Brilliant move! A sacrifice that keeps you in the game."
                    self.brilliant += 1
                    ev_type = "brilliant"
                elif was_best and gap_best_second is not None and gap_best_second >= 100 and challenging:
                    self.coach_message = f"Move {self.board.fullmove_number}: Great move! The only good move in this position."
                    self.great_moves += 1
                    ev_type = "great"
                else:
                    ev_type = None

                # «Better was …» — только для blunder/mistake
                if self.coach_message and ev_type in ("blunder", "mistake", "inaccuracy") and self.best_reply is not None:
                    if player_move is not None and player_move != self.best_reply:
                        try:
                            board_before_player = self.board.copy()
                            board_before_player.pop()
                            better_san = board_before_player.san(self.best_reply)
                            self.coach_message += f" Better was {better_san}."
                        except Exception:
                            pass

                if self.coach_message:
                    self.comments_history[len(self.board.move_stack)] = self.coach_message
                    last_san = None
                    if self.board.move_stack:
                        tmp = self.board.copy()
                        last_mv = tmp.pop()
                        try:
                            last_san = tmp.san(last_mv)
                        except Exception:
                            last_san = None
                    self.last_coach_event = {
                        "type": ev_type,
                        "move_no": self.board.fullmove_number,
                        "san": last_san,
                        "loss_cp": loss,
                        "swing_pawns": min(abs(loss) / 100.0, 20.0),
                        "fen": self.board.fen(),
                    }
            self.scores.append(info["score"])
        # -----------------------
        message = f"Engine:  {self._format_move(move):14} {self._format_engine_info(info)}"
        print(message)
        self.last_message = message
        self.last_pv = info.get("pv", [])

        self.board.push(move)

        # остановить pondering, если движок занят
        try:
            await self.engine.stop_pondering(self.board)
        except Exception:
            pass

        # анализ не должен блокировать ход дольше 1 секунды
        try:
            await asyncio.wait_for(self._analyze_position_for_player(), timeout=0.5)
        except asyncio.TimeoutError:
            print("Player analysis timeout")
            self.best_reply = None
            self.best_reply_score = None
            self.second_reply = None
            self.second_reply_score = None
            self.score_after_bot_cp = None
            self.best_line_san = None
            self.best_line_fen = None
        except Exception as e:
            print(f"Player analysis skipped: {e!r}")
            
        if len(self.board.move_stack) <= 2:
            await self.engine.start_pondering(self.board)

        return LichessMove(move.uci(), self._offer_draw(), self._resign())
        
    def get_pgn(self, result: str = "*") -> str:
        """Генерирует PGN текущей партии с комментариями тренера и оценками."""
        import datetime

        game = chess.pgn.Game.from_board(self.board)
        game.headers["White"] = self.game_info.white_name
        game.headers["Black"] = self.game_info.black_name
        game.headers["Event"] = "MrCoachBot Casual Game"
        
        # Убираем "?" и ставим валидные данные, иначе Lichess не парсит PGN
        game.headers["Site"] = "https://lichess.org"
        game.headers["Date"] = datetime.datetime.now().strftime("%Y.%m.%d")
        game.headers["Result"] = result
        
        # Проходимся по каждому ходу и вшиваем комментарии
        for i, node in enumerate(game.mainline()):
            # Сдвигаем индекс на +1, так как ключи в comments_history начинаются с 1
            if (i + 1) in self.comments_history:
                comment = self.comments_history[i + 1]
                node.comment = comment
                
                if "Blunder" in comment:
                    node.nags.add(chess.pgn.NAG_BLUNDER)
                elif "Mistake" in comment:
                    node.nags.add(chess.pgn.NAG_MISTAKE)
                elif "Inaccuracy" in comment:
                    node.nags.add(chess.pgn.NAG_DUBIOUS_MOVE)
                elif "Brilliant" in comment:
                    node.nags.add(chess.pgn.NAG_BRILLIANT_MOVE)
                elif "Great" in comment:
                    node.nags.add(chess.pgn.NAG_GOOD_MOVE)

        exporter = chess.pgn.StringExporter(headers=True, variations=False, comments=True)
        return game.accept(exporter)
        
    def build_move_records(self) -> list[dict[str, Any]]:
        board = self.board.copy()
        while board.move_stack:
            board.pop()

        bot_name = (
            self.game_info.white_name
            if self.is_white
            else self.game_info.black_name
        ).lower()

        records: list[dict[str, Any]] = []
        for ply, move in enumerate(self.board.move_stack, start=1):
            mover_is_white = board.turn
            mover_name = self.game_info.white_name if mover_is_white else self.game_info.black_name

            try:
                san = board.san(move)
            except Exception:
                san = move.uci()

            is_capture = board.is_capture(move)
            is_castling = board.is_castling(move)
            board.push(move)
            is_check = board.is_check()

            reason = "improves position"
            if is_capture:
                reason = "captures"
            elif is_check:
                reason = "gives check"
            elif is_castling:
                reason = "castles"

            records.append({
                "ply": ply,
                "move_no": (ply + 1) // 2,
                "side": "White" if mover_is_white else "Black",
                "mover": mover_name,
                "is_bot": mover_name.lower() == bot_name,
                "san": san,
                "reason": reason,
                "existing": self.comments_history.get(ply, ""),
            })

        return records
    
    def update(self, game_state_event: dict[str, Any]) -> bool:
        self.white_time = game_state_event["wtime"] / 1000
        self.black_time = game_state_event["btime"] / 1000
        self.white_offered_draw = game_state_event.get("wdraw", False)
        self.black_offered_draw = game_state_event.get("bdraw", False)

        moves = game_state_event["moves"].split()
        if len(moves) > len(self.board.move_stack):
            self.board.push(chess.Move.from_uci(moves[-1]))
            return True

        return False

    async def takeback(self) -> None:
        if len(self.board.move_stack) > 0:
            self.board.pop()
        if self.is_our_turn and len(self.board.move_stack) > 0:
            self.board.pop()
        self.best_reply = None
        self.best_reply_score = None
        self.second_reply = None
        self.second_reply_score = None
        self.score_after_bot_cp = None
        self.best_line_san = None
        self.best_line_fen = None
        self.last_pv.clear()
        await self.start_pondering()

    @property
    def is_our_turn(self) -> bool:
        return self.is_white == self.board.turn

    @property
    def is_abortable(self) -> bool:
        return len(self.board.move_stack) < 2

    @property
    def has_insufficient_material(self) -> bool:
        return self.board.has_insufficient_material(self.is_white)

    @property
    def own_time(self) -> float:
        return self.white_time if self.is_white else self.black_time

    @property
    def opponent_time(self) -> float:
        return self.black_time if self.is_white else self.white_time

    @property
    def opponent_offered_draw(self) -> bool:
        return self.black_offered_draw if self.is_white else self.white_offered_draw

    @property
    def engine_times(self) -> tuple[float, float, float]:
        if getattr(self.game_info, "speed", None) == "correspondence":
            return 60.0, 60.0, 0.0
        if self.is_white:
            if self.white_time > self.move_overhead:
                white_time = self.white_time - self.move_overhead
            else:
                white_time = self.white_time / 2.0

            return white_time, self.black_time, self.increment

        if self.black_time > self.move_overhead:
            black_time = self.black_time - self.move_overhead
        else:
            black_time = self.black_time / 2.0

        return self.white_time, black_time, self.increment

    async def start_pondering(self) -> None:
        await self.engine.start_pondering(self.board)

    async def close(self) -> None:
        await self.engine.close()

        for book_reader in self.book_settings.readers.values():
            book_reader.close()

        if self.syzygy_tablebase:
            self.syzygy_tablebase.close()

        if self.gaviota_tablebase:
            self.gaviota_tablebase.close()

    def _offer_draw(self, is_trusted: bool = True, is_draw: bool | None = None) -> bool:
        if not self.config.offer_draw.enabled:
            return False

        if not self.engine.opponent.is_engine and not self.config.offer_draw.against_humans:
            return False

        if (
            self.config.offer_draw.min_rating is not None
            and self.engine.opponent.rating is not None
            and self.engine.opponent.rating < self.config.offer_draw.min_rating
        ):
            return False

        if not self.increment and self.opponent_time < 10.0:
            return False

        if is_draw is not None:
            return is_draw

        if not is_trusted:
            return False

        subtrahend = not self.is_white and self.opponent_offered_draw
        if self.board.fullmove_number - subtrahend <= self.config.offer_draw.min_game_length:
            return False

        if len(self.scores) < self.config.offer_draw.consecutive_moves:
            return False

        for score in islice(self.scores, len(self.scores) - self.config.offer_draw.consecutive_moves, None):
            if abs(score.relative.score(mate_score=40_000)) > self.config.offer_draw.score:
                return False

        return True

    def _resign(self, is_trusted: bool = True, is_lost: bool | None = None) -> bool:
        if not self.config.resign.enabled:
            return False

        if not self.engine.opponent.is_engine and not self.config.resign.against_humans:
            return False

        if (
            self.config.resign.min_rating is not None
            and self.engine.opponent.rating is not None
            and self.engine.opponent.rating < self.config.resign.min_rating
        ):
            return False

        if not self.increment and self.opponent_time < 10.0:
            return False

        if is_lost is not None:
            return is_lost

        if not is_trusted:
            return False

        if len(self.scores) < self.config.resign.consecutive_moves:
            return False

        for score in islice(self.scores, len(self.scores) - self.config.resign.consecutive_moves, None):
            if score.relative.score(mate_score=40_000) > self.config.resign.score:
                return False

        return True

    async def _make_book_move(self) -> MoveResponse | None:
        if self.book_settings.max_depth and self.board.ply() >= self.book_settings.max_depth:
            return

        for name, book_reader in self.book_settings.readers.items():
            try:
                entries = list(book_reader.find_all(self.board))
            except struct.error:
                print(f'Skipping book "{name}" due to error.')
                continue

            if not entries:
                continue

            match self.book_settings.selection:
                case "weighted_random":
                    entries.sort(key=lambda entry: random.random() ** (1.0 / entry.weight), reverse=True)
                case "uniform_random":
                    random.shuffle(entries)
                case "best_move":
                    entries.sort(key=lambda entry: entry.weight, reverse=True)

            for entry in entries:
                if self.book_settings.allow_repetitions or not self._is_repetition(entry.move):
                    break
            else:
                continue

            weight = entry.weight / sum(entry.weight for entry in entries) * 100.0
            learn = entry.learn if self.config.opening_books.read_learn else 0
            name_str = name if len(self.book_settings.readers) > 1 else ""
            public_message = f"Book:    {self._format_move(entry.move):14}"
            private_message = f"{self._format_book_info(weight, learn)}     {name_str}"
            return MoveResponse(entry.move, public_message, private_message=private_message)

    def _get_book_settings(self) -> BookSettings:
        if not self.config.opening_books.enabled:
            return BookSettings()

        key = self._get_book_key()
        if not key:
            return BookSettings()

        books_config = self.config.opening_books.books[key]
        return BookSettings(
            books_config.selection,
            books_config.max_depth,
            books_config.allow_repetitions,
            {name: chess.polyglot.open_reader(path) for name, path in books_config.names.items()},
        )

    def _get_book_key(self) -> str | None:
        suffixes: list[str] = []
        if self.game_info.tournament_id is not None:
            suffixes.append("tournament")
        suffixes.extend(
            (
                "human" if self.game_info.opponent_is_human else "bot",
                "white" if self.is_white else "black",
                "rated" if self.game_info.rated else "casual",
            )
        )

        def check_book_key(base_name: str) -> str | None:
            for i in range(len(suffixes), -1, -1):
                for p in itertools.permutations(suffixes, i):
                    key = f"{base_name}_{'_'.join(p)}" if p else base_name
                    if key in self.config.opening_books.books:
                        return key

        if self.board.uci_variant != "chess":
            for alias in map(str.lower, self.board.aliases):
                if key := check_book_key(alias):
                    return key

            return

        if self.game_info.variant == Variant.CHESS960:
            if key := check_book_key("chess960"):
                return key

        else:
            if key := check_book_key(self.game_info.tc_str):
                return key

            if key := check_book_key(self.game_info.speed):
                return key

        return check_book_key("standard")

    async def _make_opening_explorer_move(self) -> MoveResponse | None:
        out_of_book = self.out_of_opening_explorer_counter >= 5
        too_deep = (
            False
            if self.config.online_moves.opening_explorer.max_depth is None
            else self.board.ply() >= self.config.online_moves.opening_explorer.max_depth
        )
        out_of_range = self.board.fullmove_number > 25
        too_many_moves = (
            False
            if self.config.online_moves.opening_explorer.max_moves is None
            else self.opening_explorer_counter >= self.config.online_moves.opening_explorer.max_moves
        )
        has_time = self._has_time(self.config.online_moves.opening_explorer.min_time)

        if out_of_book or too_deep or out_of_range or too_many_moves or not has_time:
            return

        if self.config.online_moves.opening_explorer.player:
            color = "white" if self.board.turn else "black"
            username = self.config.online_moves.opening_explorer.player
        elif self.config.online_moves.opening_explorer.anti:
            color = "black" if self.board.turn else "white"
            username = self.game_info.black_name if self.board.turn else self.game_info.white_name
        else:
            color = "white" if self.board.turn else "black"
            username = self.game_info.white_name if self.board.turn else self.game_info.black_name

        speeds = self.game_info.speed if self.game_info.variant == Variant.STANDARD else None
        modes = "rated" if self.game_info.rated else None

        start_time = time.perf_counter()
        response = await self.api.get_opening_explorer(
            username,
            self.board.fen(),
            self.game_info.variant,
            color,
            modes,
            speeds,
            self.config.online_moves.opening_explorer.timeout,
        )
        if response is None:
            self.out_of_opening_explorer_counter += 1
            self._reduce_own_time(time.perf_counter() - start_time)
            return

        game_count = response["white"] + response["draws"] + response["black"]
        if game_count < max(self.config.online_moves.opening_explorer.min_games, 1):
            self.out_of_opening_explorer_counter += 1
            return

        for move in response["moves"]:
            move["wins"] = move["white"] if self.board.turn else move["black"]
            move["losses"] = move["black"] if self.board.turn else move["white"]

        if self.config.online_moves.opening_explorer.only_with_wins:
            response["moves"] = list(filter(lambda move: move["wins"] > 0, response["moves"]))

            if not response["moves"]:
                self.out_of_opening_explorer_counter += 1
                return

        self.out_of_opening_explorer_counter = 0
        top_move = self._get_opening_explorer_top_move(response["moves"])
        move = chess.Move.from_uci(top_move["uci"])
        if not self.config.online_moves.opening_explorer.allow_repetitions and self._is_repetition(move):
            return

        self.opening_explorer_counter += 1
        public_message = f"Explore: {self._format_move(move):14}"
        private_message = (
            f"Performance: {top_move['performance']}      "
            f"WDL: {top_move['wins']}/{top_move['draws']}/{top_move['losses']}"
        )
        return MoveResponse(move, public_message, private_message=private_message)

    def _get_opening_explorer_top_move(self, moves: list[dict[str, Any]]) -> dict[str, Any]:
        if self.config.online_moves.opening_explorer.selection == "win_rate":

            def win_rate(move: dict[str, Any]) -> float:
                return move["wins"] / (move["white"] + move["draws"] + move["black"])

            def win_performance(move: dict[str, Any]) -> float:
                return (move["wins"] - move["losses"]) / (move["white"] + move["draws"] + move["black"])

            moves.sort(key=win_rate, reverse=True)
            return max(moves, key=win_performance)

        if self.config.online_moves.opening_explorer.anti:
            return min(moves, key=itemgetter("performance"))

        return max(moves, key=itemgetter("performance"))

    async def _make_cloud_move(self) -> MoveResponse | None:
        out_of_book = self.out_of_cloud_counter >= 5
        too_deep = (
            False
            if self.config.online_moves.lichess_cloud.max_depth is None
            else self.board.ply() >= self.config.online_moves.lichess_cloud.max_depth
        )
        too_many_moves = (
            False
            if self.config.online_moves.lichess_cloud.max_moves is None
            else self.cloud_counter >= self.config.online_moves.lichess_cloud.max_moves
        )
        has_time = self._has_time(self.config.online_moves.lichess_cloud.min_time)

        if out_of_book or too_deep or too_many_moves or not has_time:
            return

        start_time = time.perf_counter()
        response = await self.api.get_cloud_eval(
            self.board.fen().replace("[", "/").replace("]", ""),
            self.game_info.variant,
            self.config.online_moves.lichess_cloud.timeout,
        )
        if response is None:
            self.out_of_cloud_counter += 1
            self._reduce_own_time(time.perf_counter() - start_time)
            return

        if "error" in response:
            self.out_of_cloud_counter += 1
            return

        if response["depth"] < self.config.online_moves.lichess_cloud.min_eval_depth:
            self.out_of_cloud_counter += 1
            return

        self.out_of_cloud_counter = 0
        pv = [chess.Move.from_uci(uci_move) for uci_move in response["pvs"][0]["moves"].split()]
        if not self.config.online_moves.lichess_cloud.allow_repetitions and self._is_repetition(pv[0]):
            return

        self.cloud_counter += 1
        if "mate" in response["pvs"][0]:
            score = chess.engine.PovScore(chess.engine.Mate(response["pvs"][0]["mate"]), chess.WHITE)
        else:
            score = chess.engine.PovScore(chess.engine.Cp(response["pvs"][0]["cp"]), chess.WHITE)

        if self.config.online_moves.lichess_cloud.trust_eval:
            self.scores.append(score)

        message = f"Cloud:   {self._format_move(pv[0]):14} {self._format_score(score)}     Depth: {response['depth']}"
        return MoveResponse(pv[0], message, pv=pv, trusted_eval=self.config.online_moves.lichess_cloud.trust_eval)

    async def _make_chessdb_move(self) -> MoveResponse | None:
        out_of_book = self.out_of_chessdb_counter >= 5
        too_deep = (
            False
            if self.config.online_moves.chessdb.max_depth is None
            else self.board.ply() >= self.config.online_moves.chessdb.max_depth
        )
        too_many_moves = (
            False
            if self.config.online_moves.chessdb.max_moves is None
            else self.chessdb_counter >= self.config.online_moves.chessdb.max_moves
        )
        has_time = self._has_time(self.config.online_moves.chessdb.min_time)
        is_endgame = chess.popcount(self.board.occupied) <= 7

        if out_of_book or too_deep or too_many_moves or not has_time or is_endgame:
            return

        start_time = time.perf_counter()
        response = await self.api.get_chessdb_eval(
            self.board.fen(shredder=self.board.chess960),
            self.config.online_moves.chessdb.best_move,
            self.config.online_moves.chessdb.timeout,
        )
        if response is None:
            self.out_of_chessdb_counter += 1
            self._reduce_own_time(time.perf_counter() - start_time)
            return

        if response["status"] != "ok":
            if response["status"] != "unknown":
                print(f"ChessDB: {response['status']}")
            self.out_of_chessdb_counter += 1
            return

        self.out_of_chessdb_counter = 0
        pv = [chess.Move.from_uci(uci_move) for uci_move in response["pv"]]
        if not self.config.online_moves.chessdb.allow_repetitions and self._is_repetition(pv[0]):
            return

        self.chessdb_counter += 1
        score = chess.engine.PovScore(chess.engine.Cp(response["score"]), self.board.turn)
        if self.config.online_moves.chessdb.trust_eval:
            self.scores.append(score)

        message = f"ChessDB: {self._format_move(pv[0]):14} {self._format_score(score)}     Depth: {response['depth']}"
        move = self._to_chess960(pv[0]) if self.board.chess960 else pv[0]
        return MoveResponse(move, message, pv=pv, trusted_eval=self.config.online_moves.chessdb.trust_eval)

    def _probe_gaviota(self, moves: Iterable[chess.Move]) -> GaviotaResult:
        assert self.gaviota_tablebase

        best_move = chess.Move.null()
        best_wdl = -2
        best_dtm = 1_000_000
        board_copy = self.board.copy(stack=False)
        for move in moves:
            board_copy.push(move)

            if board_copy.is_checkmate():
                return GaviotaResult(move, 2, 0)

            dtm = -self.gaviota_tablebase.probe_dtm(board_copy)
            wdl = self._value_to_wdl(dtm, board_copy.halfmove_clock)

            if best_move:
                if wdl > best_wdl:
                    best_move = move
                    best_wdl = wdl
                    best_dtm = dtm
                elif wdl == best_wdl and dtm < best_dtm:
                    best_move = move
                    best_dtm = dtm
            else:
                best_move = move
                best_wdl = wdl
                best_dtm = dtm

            board_copy.pop()

        return GaviotaResult(best_move, best_wdl, best_dtm)

    async def _make_gaviota_move(self) -> MoveResponse | None:
        match chess.popcount(self.board.occupied):
            case pieces if pieces > self.config.gaviota.max_pieces + 1:
                return
            case pieces if pieces == self.config.gaviota.max_pieces + 1:
                if self._has_mate_score():
                    return

                try:
                    result = self._probe_gaviota(self.board.generate_legal_captures())
                except KeyError:
                    return

                if result.wdl < 2:
                    return
            case _:
                try:
                    result = self._probe_gaviota(self.board.generate_legal_moves())
                except KeyError:
                    return

        match result.wdl:
            case 2:
                egtb_info = self._format_egtb_info("win", dtm=result.dtm)
                offer_draw = False
                resign = False
            case 0:
                egtb_info = self._format_egtb_info("draw", dtm=0)
                offer_draw = True
                resign = False
            case -2:
                egtb_info = self._format_egtb_info("loss", dtm=result.dtm)
                offer_draw = False
                resign = True
            case _:
                return

        await self.engine.stop_pondering(self.board)
        message = f"Gaviota: {self._format_move(result.move):14} {egtb_info}"
        return MoveResponse(result.move, message, is_draw=offer_draw, is_lost=resign)

    def _probe_syzygy(self, moves: Iterable[chess.Move]) -> SyzygyResult:
        assert self.syzygy_tablebase

        best_move = chess.Move.null()
        best_wdl = -2
        best_dtz = 1_000_000
        best_real_dtz = 0
        board_copy = self.board.copy(stack=False)
        for move in moves:
            board_copy.push(move)

            dtz = -self.syzygy_tablebase.probe_dtz(board_copy)
            wdl = self._value_to_wdl(dtz, board_copy.halfmove_clock)

            real_dtz = dtz
            if board_copy.halfmove_clock == 0:
                if wdl < 0:
                    dtz += 10_000
                elif wdl > 0:
                    dtz -= 10_000

            if best_move:
                if wdl > best_wdl:
                    best_move = move
                    best_wdl = wdl
                    best_dtz = dtz
                    best_real_dtz = real_dtz
                elif wdl == best_wdl and dtz < best_dtz:
                    best_move = move
                    best_dtz = dtz
                    best_real_dtz = real_dtz
            else:
                best_move = move
                best_wdl = wdl
                best_dtz = dtz
                best_real_dtz = real_dtz

            board_copy.pop()

        return SyzygyResult(best_move, best_wdl, best_real_dtz)

    async def _make_syzygy_move(self) -> MoveResponse | None:
        match chess.popcount(self.board.occupied):
            case pieces if pieces > self.syzygy_config.max_pieces + 1 or self._has_mate_score():
                return
            case pieces if pieces == self.syzygy_config.max_pieces + 1:
                try:
                    result = self._probe_syzygy(self.board.generate_legal_captures())
                except KeyError:
                    return

                if result.wdl < 2:
                    return
            case _:
                try:
                    result = self._probe_syzygy(self.board.generate_legal_moves())
                except KeyError:
                    return

        match result.wdl:
            case 2:
                egtb_info = self._format_egtb_info("win", dtz=result.dtz)
                offer_draw = False
                resign = False
            case 1:
                egtb_info = self._format_egtb_info("cursed win", dtz=result.dtz)
                offer_draw = False
                resign = False
            case 0:
                egtb_info = self._format_egtb_info("draw", dtz=0)
                offer_draw = True
                resign = False
            case -1:
                egtb_info = self._format_egtb_info("blessed loss", dtz=result.dtz)
                offer_draw = True
                resign = False
            case -2:
                egtb_info = self._format_egtb_info("loss", dtz=result.dtz)
                offer_draw = False
                resign = True

        await self.engine.stop_pondering(self.board)
        message = f"Syzygy:  {self._format_move(result.move):14} {egtb_info}"
        return MoveResponse(result.move, message, is_draw=offer_draw, is_lost=resign)

    @staticmethod
    def _value_to_wdl(value: int, halfmove_clock: int) -> Literal[-2, -1, 0, 1, 2]:
        if value > 0:
            if value + halfmove_clock <= 100:
                return 2

            return 1

        if value < 0:
            if value - halfmove_clock >= -100:
                return -2

            return -1

        return 0

    def _get_syzygy_tablebase(self) -> chess.syzygy.Tablebase | None:
        if not (self.syzygy_config.enabled and self.syzygy_config.instant_play):
            return

        tablebase = chess.syzygy.open_tablebase(self.syzygy_config.paths[0], VariantBoard=type(self.board))

        for path in self.syzygy_config.paths[1:]:
            tablebase.add_directory(path)

        return tablebase

    def _get_gaviota_tablebase(self) -> chess.gaviota.PythonTablebase | chess.gaviota.NativeTablebase | None:
        if not self.config.gaviota.enabled:
            return

        tablebase = chess.gaviota.open_tablebase(self.config.gaviota.paths[0])

        for path in self.config.gaviota.paths[1:]:
            tablebase.add_directory(path)

        return tablebase

    async def _make_egtb_move(self) -> MoveResponse | None:
        max_pieces = 8 if self.board.uci_variant == "chess" else 7
        match chess.popcount(self.board.occupied):
            case pieces if pieces > max_pieces + 1:
                return
            case pieces if pieces == max_pieces + 1:
                if not any(self.board.generate_legal_captures()):
                    return

        if not self._has_time(self.config.online_moves.online_egtb.min_time) or self._has_mate_score():
            return

        variant = "standard" if self.board.uci_variant == "chess" else self.board.uci_variant
        assert variant

        start_time = time.perf_counter()
        response = await self.api.get_egtb(self.board.fen(), variant, self.config.online_moves.online_egtb.timeout)
        if response is None:
            self._reduce_own_time(time.perf_counter() - start_time)
            return

        outcome: str = response["category"]
        if outcome == "unknown":
            return

        uci_move: str = response["moves"][0]["uci"]
        dtz: int | None = -response["moves"][0]["dtz"] if response["moves"][0]["dtz"] is not None else None
        dtm: int | None = -response["moves"][0]["dtm"] if response["moves"][0]["dtm"] is not None else None
        dtc: int | None = -response["moves"][0]["dtc"] if response["moves"][0]["dtc"] is not None else None
        offer_draw = outcome in {"draw", "blessed loss"}
        resign = outcome == "loss"
        move = chess.Move.from_uci(uci_move)
        message = f"EGTB:    {self._format_move(move):14} {self._format_egtb_info(outcome, dtz, dtm, dtc)}"
        return MoveResponse(move, message, is_draw=offer_draw, is_lost=resign)

    def _format_move(self, move: chess.Move) -> str:
        if self.board.turn:
            move_number = f"{self.board.fullmove_number}."
            return f"{move_number:4} {self.board.san(move)}"

        move_number = f"{self.board.fullmove_number}..."
        return f"{move_number:6} {self.board.san(move)}"

    def _format_engine_info(self, info: chess.engine.InfoDict) -> str:
        info_score = info.get("score")
        score = f"{self._format_score(info_score):7}" if info_score else 7 * " "

        info_depth = info.get("depth")
        info_seldepth = info.get("seldepth")
        depth_str = f"{info_depth}/{info_seldepth}"
        depth = f"{depth_str:6}" if info_depth and info_seldepth else 6 * " "

        info_nodes = info.get("nodes")
        nodes = f"Nodes: {self._format_number(info_nodes)}" if info_nodes else 14 * " "

        info_nps = info.get("nps")
        nps = f"NPS: {self._format_number(info_nps)}" if info_nps else 12 * " "

        if info_time := info.get("time"):
            minutes, seconds = divmod(round(info_time, 1), 60)
            time_str = f"MT: {minutes:02.0f}:{seconds:004.1f}"
        else:
            time_str = 11 * " "

        info_hashfull = info.get("hashfull")
        hashfull = 13 * " " if info_hashfull is None else f"Hash: {info_hashfull / 10:5.1f} %"

        info_tbhits = info.get("tbhits")
        tbhits = f"TB: {self._format_number(info_tbhits)}" if info_tbhits else ""
        delimiter = 5 * " "

        return delimiter.join((score, depth, nodes, nps, time_str, hashfull, tbhits))

    @staticmethod
    def _format_number(number: int) -> str:
        units: list[tuple[str, int, int]] = [
            ("T", 1_000_000_000_000, 999_950_000_000),
            ("G", 1_000_000_000, 999_950_000),
            ("M", 1_000_000, 999_950),
            ("k", 1_000, 1_000),
        ]

        for suffix, value, threshold in units:
            if number >= threshold:
                return f"{number / value:5.1f} {suffix}"

        return f"{number:5}  "

    def _format_score(self, score: chess.engine.PovScore) -> str:
        if not score.is_mate():
            if cp_score := score.pov(self.board.turn).score():
                cp_score /= 100
                return format(cp_score, "+7.2f")

            return "   0.00"

        return str(score.pov(self.board.turn))

    @staticmethod
    def _format_egtb_info(outcome: str, dtz: int | None = None, dtm: int | None = None, dtc: int | None = None) -> str:
        outcome_str = f"{outcome:>7}"
        dtz_str = f"DTZ: {dtz}" if dtz else ""
        dtm_str = f"DTM: {dtm}" if dtm else ""
        dtc_str = f"DTC: {dtc}" if dtc else ""
        delimiter = 5 * " "

        return delimiter.join(filter(None, [outcome_str, dtz_str, dtm_str, dtc_str]))

    @staticmethod
    def _format_book_info(weight: float, learn: int) -> str:
        output = f"{weight:>5.0f} %"
        if learn:
            output += f"     Performance: {learn >> 20}"
            win = (learn >> 10 & 0b1111111111) / 10.2
            draw = (learn & 0b1111111111) / 10.2
            loss = max(100.0 - win - draw, 0.0)
            output += f"     WDL: {win:5.1f} % {draw:5.1f} % {loss:5.1f} %"

        return output

    def _get_move_sources(self) -> list[Callable[[], Awaitable[MoveResponse | None]]]:
        sources: list[Callable[[], Awaitable[MoveResponse | None]]] = []

        sources.extend(self._get_endgame_sources())

        opening_sources = self._get_opening_sources()
        opening_sources.sort(key=lambda source: source.priority, reverse=True)

        sources.extend([source.method for source in opening_sources if source.is_available])

        return sources

    def _get_endgame_sources(self) -> list[Callable[[], Awaitable[MoveResponse | None]]]:
        sources: list[Callable[[], Awaitable[MoveResponse | None]]] = []

        if self.config.gaviota.enabled and self.board.uci_variant == "chess":
            sources.append(self._make_gaviota_move)

        if self.syzygy_config.enabled and self.syzygy_config.instant_play:
            sources.append(self._make_syzygy_move)

        if self.config.online_moves.online_egtb.enabled and self.board.uci_variant in {"chess", "antichess", "atomic"}:
            sources.append(self._make_egtb_move)

        return sources

    def _get_opening_sources(self) -> list[MoveSource]:
        sources: list[MoveSource] = []

        if self.config.opening_books.enabled:
            sources.append(MoveSource(method=self._make_book_move, priority=self.config.opening_books.priority))

        explorer_config = self.config.online_moves.opening_explorer
        if explorer_config.enabled:
            sources.append(
                MoveSource(
                    method=self._make_opening_explorer_move,
                    priority=explorer_config.priority,
                    conditions=[
                        self._check_book_condition(explorer_config.only_without_book),
                        self._check_variant_condition(explorer_config.use_for_variants),
                        self._check_variant_condition(explorer_config.player != "masters"),
                    ],
                )
            )

        cloud_config = self.config.online_moves.lichess_cloud
        if cloud_config.enabled:
            sources.append(
                MoveSource(
                    method=self._make_cloud_move,
                    priority=cloud_config.priority,
                    conditions=[
                        self._check_book_condition(cloud_config.only_without_book),
                        self._check_variant_condition(cloud_config.use_for_variants),
                    ],
                )
            )

        chessdb_config = self.config.online_moves.chessdb
        if chessdb_config.enabled:
            sources.append(
                MoveSource(
                    method=self._make_chessdb_move,
                    priority=chessdb_config.priority,
                    conditions=[
                        self._check_book_condition(chessdb_config.only_without_book),
                        self.board.uci_variant == "chess",
                    ],
                )
            )

        return sources

    def _check_book_condition(self, only_without_book: bool) -> bool:
        return not only_without_book or not self.book_settings.readers

    def _check_variant_condition(self, variant_condition: bool) -> bool:
        return self.board.uci_variant == "chess" or variant_condition

    def _get_move_overhead(self, engine_config: EngineConfig) -> float:
        return max(self.game_info.initial_time_ms / 60_000 * engine_config.move_overhead_multiplier, 1.0)

    def _has_time(self, min_time: float) -> bool:
        if len(self.board.move_stack) < 2:
            return True

        if not self.increment:
            min_time += 10.0

        return self.own_time >= min_time

    def _reduce_own_time(self, seconds: float) -> None:
        if len(self.board.move_stack) < 2:
            return

        if self.is_white:
            self.white_time -= seconds
        else:
            self.black_time -= seconds

    def _is_repetition(self, move: chess.Move) -> bool:
        board = self.board.copy()
        board.push(move)
        return board.is_repetition(count=2)

    def _has_mate_score(self) -> bool:
        if not self.scores:
            return False

        mate = self.scores[-1].relative.mate()
        return mate is not None and mate > 0

    def _to_chess960(self, move: chess.Move) -> chess.Move:
        if move.from_square == chess.E1 and self.board.kings & chess.BB_E1:
            if move.to_square == chess.G1 and not self.board.rooks & chess.BB_G1:
                return chess.Move(chess.E1, chess.H1)

            if move.to_square == chess.C1 and not self.board.rooks & chess.BB_C1:
                return chess.Move(chess.E1, chess.A1)

        elif move.from_square == chess.E8 and self.board.kings & chess.BB_E8:
            if move.to_square == chess.G8 and not self.board.rooks & chess.BB_G8:
                return chess.Move(chess.E8, chess.H8)

            if move.to_square == chess.C8 and not self.board.rooks & chess.BB_C8:
                return chess.Move(chess.E8, chess.A8)

        return move
