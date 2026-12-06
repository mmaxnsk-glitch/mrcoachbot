import random
import asyncio
import os
import subprocess

import chess
import chess.engine

from configs import EngineConfig, LimitConfig, SyzygyConfig


class Engine:
    def __init__(
        self,
        transport: asyncio.SubprocessTransport,
        engine: chess.engine.UciProtocol,
        ponder: bool,
        opponent: chess.engine.Opponent,
        limit_config: LimitConfig,
    ) -> None:
        self.transport = transport
        self.engine = engine
        self.ponder = ponder
        self.opponent = opponent
        self.limit_config = limit_config

    @classmethod
    async def from_config(
        cls, engine_config: EngineConfig, syzygy_config: SyzygyConfig, opponent: chess.engine.Opponent
    ) -> "Engine":
        stderr = subprocess.DEVNULL if engine_config.silence_stderr else None

        transport, engine = await chess.engine.popen_uci(engine_config.path, stderr=stderr)

        await cls._configure_engine(engine, engine_config, syzygy_config)
        await engine.send_opponent_information(opponent=opponent)

        return cls(transport, engine, engine_config.ponder, opponent, engine_config.limits)

    @classmethod
    async def test(cls, engine_config: EngineConfig) -> None:
        stderr = subprocess.DEVNULL if engine_config.silence_stderr else None

        transport, engine = await chess.engine.popen_uci(engine_config.path, stderr=stderr)
        await cls._configure_engine(engine, engine_config, SyzygyConfig(False, [], 0, False))
        result = await engine.play(chess.Board(), chess.engine.Limit(time=0.1), info=chess.engine.INFO_ALL)

        if not result.move:
            raise RuntimeError("Engine could not make a move!")

        await engine.quit()
        transport.close()

    @staticmethod
    async def _configure_engine(
        engine: chess.engine.UciProtocol, engine_config: EngineConfig, syzygy_config: SyzygyConfig
    ) -> None:
        for name, value in engine_config.uci_options.items():
            if name.lower() in chess.engine.MANAGED_OPTIONS:
                print(f'UCI option "{name}" ignored as it is managed by the bot.')
            elif name in engine.options:
                await engine.configure({name: value})
            else:
                print(f'UCI option "{name}" ignored as it is not supported by the engine.')

        if not syzygy_config.enabled:
            return

        if "SyzygyPath" in engine.options and "SyzygyPath" not in engine_config.uci_options:
            delimiter = ";" if os.name == "nt" else ":"
            await engine.configure({"SyzygyPath": delimiter.join(syzygy_config.paths)})

        if "SyzygyProbeLimit" in engine.options and "SyzygyProbeLimit" not in engine_config.uci_options:
            await engine.configure({"SyzygyProbeLimit": syzygy_config.max_pieces})

    @property
    def name(self) -> str:
        return self.engine.id["name"]

    async def make_move(
        self, board: chess.Board, white_time: float, black_time: float, increment: float, skill_level: int | None = None
    ) -> tuple[chess.Move, chess.engine.InfoDict]:
        
        # Настройки для уровней от 0 до 19 (плавная человеческая шкала)
        ENGINE_PROFILES = {
            0:  {"depth": 1, "nodes": 30,   "random": 0.95},
            1:  {"depth": 1, "nodes": 50,   "random": 0.80},
            2:  {"depth": 1, "nodes": 100,  "random": 0.60},
            3:  {"depth": 2, "nodes": 150,  "random": 0.40},
            4:  {"depth": 2, "nodes": 200,  "random": 0.20},
            5:  {"depth": 2, "nodes": 300,  "random": 0.10},
            6:  {"depth": 3, "nodes": 400,  "random": 0.05},
            7:  {"depth": 3, "nodes": 500,  "random": 0.00},
            8:  {"depth": 4, "nodes": 800,  "random": 0.00},
            9:  {"depth": 4, "nodes": 1500, "random": 0.00},
            10: {"depth": 5, "nodes": 3000, "random": 0.00},
            11: {"depth": 6, "nodes": 5000, "random": 0.00},
            12: {"depth": 7, "nodes": 8000, "random": 0.00},
            13: {"depth": 8, "nodes": None, "random": 0.00},
            14: {"depth": 9, "nodes": None, "random": 0.00},
            15: {"depth": 10, "nodes": None,"random": 0.00},
            16: {"depth": 11, "nodes": None,"random": 0.00},
            17: {"depth": 13, "nodes": None,"random": 0.00},
            18: {"depth": 15, "nodes": None,"random": 0.00},
            19: {"depth": 17, "nodes": None,"random": 0.00},
        }

        if skill_level is not None and skill_level < 20:
            profile = ENGINE_PROFILES.get(skill_level, ENGINE_PROFILES[19])
            
            if random.random() < profile["random"]:
                move = random.choice(list(board.legal_moves))
                return move, {}

            limit = chess.engine.Limit(depth=profile["depth"], nodes=profile["nodes"])
            ponder = False
            
        elif len(board.move_stack) < 2:
            time_limit = 10.0 if self.opponent.is_engine else 5.0
            if self.limit_config.time:
                time_limit = min(time_limit, self.limit_config.time)

            limit = chess.engine.Limit(time=time_limit, depth=self.limit_config.depth, nodes=self.limit_config.nodes)
            ponder = False
        else:
            limit = chess.engine.Limit(
                white_clock=white_time,
                white_inc=increment,
                black_clock=black_time,
                black_inc=increment,
                time=self.limit_config.time,
                depth=self.limit_config.depth,
                nodes=self.limit_config.nodes,
            )
            ponder = self.ponder

        result = await self.engine.play(board, limit, info=chess.engine.INFO_ALL, ponder=ponder)

        if not result.move:
            raise RuntimeError("Engine could not make a move!")

        return result.move, result.info
    async def start_pondering(self, board: chess.Board) -> None:
        if self.ponder:
            await self.engine.analysis(board)

    async def stop_pondering(self, board: chess.Board) -> None:
        if self.ponder:
            self.ponder = False
            await self.engine.analysis(board, chess.engine.Limit(time=0.001))

    async def close(self) -> None:
        try:
            await asyncio.wait_for(self.engine.quit(), 5.0)
        except TimeoutError:
            print("Engine could not be terminated cleanly.")

        self.transport.close()




    async def set_uci_option(self, name: str, value) -> bool:
        if name not in self.engine.options:
            print(f'UCI option "{name}" is not supported by the engine.')
            return False
        await self.engine.configure({name: value})
        return True
