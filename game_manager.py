import asyncio
import json
import os
import time
from asyncio import Event, Task
from collections import deque
from typing import Any

from api import API
from botli_dataclasses import Challenge, ChallengeRequest, Tournament, TournamentRequest
from challenger import Challenger
from config import Config
from game import Game
from matchmaking import Matchmaking
from utils import get_future_timestamp


class GameManager:
    def __init__(self, api: API, config: Config, username: str) -> None:
        self.api = api
        self.config = config
        self.username = username

        self.challenger = Challenger(api)
        self.changed_event = Event()
        self.matchmaking = Matchmaking(api, config, username)

        self.challenge_requests: deque[ChallengeRequest] = deque()
        self.current_matchmaking_game_id: str | None = None
        self.is_rate_limited = False
        self.is_running = True
        self.matchmaking_enabled = False
        self.next_matchmaking: float | None = None
        self.open_challenges: deque[Challenge] = deque()
        self.reserved_game_spots = 0
        self.started_game_events: deque[dict[str, Any]] = deque()
        self.tasks: dict[Task[None], Game] = {}
        self.tournament_requests: deque[TournamentRequest] = deque()
        self.tournament_ids_to_leave: deque[str] = deque()
        self.unstarted_tournaments: dict[str, Tournament] = {}
        self.tournaments_to_join: deque[Tournament] = deque()
        self.tournaments: dict[str, Tournament] = {}
        self.skill_levels_file = "game_skill_levels.json"
        self.skill_levels: dict[str, int] = self._load_skill_levels()
        self.player_stats_file = "player_stats.json"
        self.player_stats: dict[str, dict] = self._load_player_stats()
        self.correspondence_checkin_period = 600  # секунд между проверками активных correspondence-игр
        self.correspondence_resume_in_flight: set[str] = set()
        self.active_opponent_ids: set[str] = set()
        self.game_to_opponent: dict[str, str] = {}

    def stop(self):
        self.is_running = False
        self.changed_event.set()

    def _load_player_stats(self) -> dict[str, dict]:
        if not os.path.exists(self.player_stats_file):
            return {}
        try:
            with open(self.player_stats_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except (json.JSONDecodeError, OSError, ValueError):
            pass
        return {}

    def _save_player_stats(self) -> None:
        try:
            with open(self.player_stats_file, "w", encoding="utf-8") as f:
                json.dump(self.player_stats, f, ensure_ascii=False, indent=2)
        except OSError as e:
            print(f"Could not save player stats: {e}")


    def get_streak_adjust(self, username: str, mode_key: str) -> int:
        user = self.player_stats.get(username.lower()) or {}
        entry = user.get(mode_key) if isinstance(user, dict) else None
        if not isinstance(entry, dict):
            return 0
        try:
            return int(entry.get("skill_offset", 0))
        except (TypeError, ValueError):
            return 0

    def get_player_history(self, username: str, mode_key: str) -> dict | None:
        user = self.player_stats.get(username.lower()) or {}
        entry = user.get(mode_key) if isinstance(user, dict) else None
        if not isinstance(entry, dict):
            return None
        return entry
    
    def update_player_stats(self, username: str, mode_key: str, result: str) -> None:
        """result: 'win' | 'loss' | 'draw' (с точки зрения игрока)."""
        key = username.lower()
        user = self.player_stats.get(key)
        if not isinstance(user, dict):
            user = {}
        entry = user.get(mode_key)
        if not isinstance(entry, dict):
            entry = {
                "wins": 0, "losses": 0, "draws": 0,
                "streak": 0, "skill_offset": 0,
            }

        milestones = (3, 6, 9, 12)
        cap = 5

        if result == "win":
            entry["wins"] = int(entry.get("wins", 0)) + 1
            entry["streak"] = max(int(entry.get("streak", 0)), 0) + 1
            if entry["streak"] in milestones:
                entry["skill_offset"] = min(cap, int(entry.get("skill_offset", 0)) + 1)
        elif result == "loss":
            entry["losses"] = int(entry.get("losses", 0)) + 1
            entry["streak"] = min(int(entry.get("streak", 0)), 0) - 1
            if -entry["streak"] in milestones:
                entry["skill_offset"] = max(-cap, int(entry.get("skill_offset", 0)) - 1)
        else:
            entry["draws"] = int(entry.get("draws", 0)) + 1
            entry["streak"] = 0

        entry["last_result"] = result
        entry["last_seen"] = time.strftime("%Y-%m-%d")
        user[mode_key] = entry
        self.player_stats[key] = user
        self._save_player_stats()
        print(
            f"Player stats [{mode_key}]: {key} -> {result}, "
            f"streak={entry['streak']}, offset={entry['skill_offset']}"
        )
    
    def _load_skill_levels(self) -> dict[str, int]:
        if not os.path.exists(self.skill_levels_file):
            return {}
        try:
            with open(self.skill_levels_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return {str(k): int(v) for k, v in data.items()}
        except (json.JSONDecodeError, OSError, ValueError):
            pass
        return {}

    def _save_skill_levels(self) -> None:
        try:
            with open(self.skill_levels_file, "w", encoding="utf-8") as f:
                json.dump(self.skill_levels, f)
        except OSError as e:
            print(f"Could not save skill levels: {e}")

    def get_skill_level(self, game_id: str) -> int | None:
        return self.skill_levels.get(game_id)

    def set_skill_level(self, game_id: str, level: int) -> None:
        self.skill_levels[game_id] = level
        self._save_skill_levels()

    async def run(self) -> None:
        asyncio.create_task(self.correspondence_poller())
        while self.is_running:
            try:
                async with asyncio.timeout_at(self.next_matchmaking):
                    await self.changed_event.wait()
            except TimeoutError:
                await self._check_matchmaking()
                continue

            self.changed_event.clear()

            while started_game_event := self._get_next_started_game_event():
                await self._start_game(started_game_event)

            while self.tournament_ids_to_leave:
                await self._leave_tournament_id(self.tournament_ids_to_leave.popleft())

            while self.tournament_requests:
                await self._process_tournament_request(self.tournament_requests.popleft())

            while tournament := self._get_next_tournament_to_join():
                await self._join_tournament(tournament)

            while challenge := self._get_next_challenge():
                await self._accept_challenge(challenge)

            while challenge_request := self._get_next_challenge_request():
                await self._create_challenge(challenge_request)

        for tournament in self.unstarted_tournaments.values():
            tournament.cancel()

        for tournament in self.tournaments.values():
            tournament.cancel()
            await self.api.withdraw_tournament(tournament.id_)

        for task in list(self.tasks):
            await task

    @property
    def is_busy(self) -> bool:
        return len(self.tasks) + len(self.tournaments) + self.reserved_game_spots >= self.config.challenge.concurrency

    def add_challenge(self, challenge: Challenge) -> None:
        if challenge not in self.open_challenges:
            self.open_challenges.append(challenge)
            self.changed_event.set()

    def request_challenge(self, *challenge_requests: ChallengeRequest) -> None:
        self.challenge_requests.extend(challenge_requests)
        self.changed_event.set()

    def remove_challenge(self, challenge: Challenge) -> None:
        if challenge in self.open_challenges:
            self.open_challenges.remove(challenge)
            self.changed_event.set()

    def on_game_started(self, game_event: dict[str, Any]) -> None:
        if game_event["id"] in {started_game_event["id"] for started_game_event in self.started_game_events}:
            return

        if game_event["id"] in {game.game_id for game in self.tasks.values()}:
            return

        self.started_game_events.append(game_event)
        self.changed_event.set()


    async def correspondence_poller(self) -> None:
        """Polling-цикл для correspondence: подхватывает игры, начавшиеся пока бот был оффлайн.
        Использует GET /api/account/playing, чтобы найти активные заочные игры, где ход наш."""
        while self.is_running:
            await asyncio.sleep(self.correspondence_checkin_period)
            if not self.is_running:
                return
            try:
                playing = await self.api.get_account_playing()
            except Exception as e:
                print(f"Correspondence poll error: {e!r}")
                continue

            for g in playing:
                if g.get("speed") != "correspondence":
                    continue
                if not g.get("isMyTurn"):
                    continue
                gid = g.get("gameId")
                if not gid:
                    continue
                if gid in self.correspondence_resume_in_flight:
                    continue
                if gid in {game.game_id for game in self.tasks.values()}:
                    continue
                if gid in {evt["id"] for evt in self.started_game_events}:
                    continue
                self.correspondence_resume_in_flight.add(gid)
                print(f"Correspondence: resuming game {gid} (our turn)")
                opp = g.get("opponent") or {}
                opp_id = (opp.get("id") or opp.get("username") or opp.get("name") or "").lower() or None
                self.on_game_started({
                    "id": gid,
                    "speed": "correspondence",
                    "opponent": {"id": opp_id} if opp_id else {},
                })
    
    def start_matchmaking(self) -> None:
        self.matchmaking_enabled = True
        self._set_next_matchmaking(1)
        self.changed_event.set()

    def stop_matchmaking(self) -> bool:
        if not self.matchmaking_enabled:
            return False

        self.matchmaking_enabled = False
        self.next_matchmaking = None
        self.changed_event.set()
        return True

    def request_tournament_joining(self, tournament_id: str, team: str | None, password: str | None) -> None:
        self.tournament_requests.append(TournamentRequest(tournament_id, team, password))
        self.changed_event.set()

    def request_tournament_leaving(self, tournament_id: str) -> None:
        self.tournament_ids_to_leave.append(tournament_id)
        self.changed_event.set()

    async def _process_tournament_request(self, tournament_request: TournamentRequest) -> None:
        if tournament_request.id_ in self.unstarted_tournaments:
            return

        if tournament_request.id_ in self.tournaments:
            return

        if tournament_request.id_ in {tournament.id_ for tournament in self.tournaments_to_join}:
            return

        tournament_info = await self.api.get_tournament_info(tournament_request.id_)
        if not tournament_info:
            print(f'Tournament "{tournament_request.id_}" not found.')
            return

        tournament = Tournament.from_tournament_info(tournament_info)
        tournament.team = tournament_request.team
        tournament.password = tournament_request.password

        if not tournament.bots_allowed:
            print(f'BOTs are not allowed in tournament "{tournament.name}".')
            return

        if tournament.seconds_to_start <= 0.0:
            self.tournaments_to_join.append(tournament)
            return

        tournament.start_task = asyncio.create_task(self._tournament_start_task(tournament))
        self.unstarted_tournaments[tournament.id_] = tournament
        print(f'Added tournament "{tournament.name}". Waiting for its start time to join.')

    async def _join_tournament(self, tournament: Tournament) -> None:
        if tournament.seconds_to_finish <= 0.0:
            print(f'Tournament "{tournament.name}" is already finished.')
            return

        if await self.api.join_tournament(tournament.id_, tournament.team, tournament.password):
            tournament.end_task = asyncio.create_task(self._tournament_end_task(tournament))
            self.tournaments[tournament.id_] = tournament
            print(f'Joined tournament "{tournament.name}". Awaiting games ...')

    async def _leave_tournament_id(self, tournament_id: str) -> None:
        if tournament := self.unstarted_tournaments.pop(tournament_id, None):
            tournament.cancel()
            print(f'Removed unstarted tournament "{tournament.name}".')

        if tournament := self.tournaments.pop(tournament_id, None):
            await self.api.withdraw_tournament(tournament_id)
            tournament.cancel()
            print(f'Left tournament "{tournament.name}".')

        for tournament in list(self.tournaments_to_join):
            if tournament.id_ == tournament_id:
                self.tournaments_to_join.remove(tournament)
                print(f'Removed unjoined tournament "{tournament.name}".')

        self._set_next_matchmaking(1)

    async def _tournament_start_task(self, tournament: Tournament) -> None:
        await asyncio.sleep(tournament.seconds_to_start)

        del self.unstarted_tournaments[tournament.id_]
        self.tournaments_to_join.append(tournament)
        print(f'Tournament "{tournament.name}" has started.')
        self.changed_event.set()

    async def _tournament_end_task(self, tournament: Tournament) -> None:
        await asyncio.sleep(tournament.seconds_to_finish)

        del self.tournaments[tournament.id_]
        print(f'Tournament "{tournament.name}" has ended.')
        self._set_next_matchmaking(self.config.matchmaking.delay)
        self.changed_event.set()

    def _set_next_matchmaking(self, delay: int) -> None:
        if not self.matchmaking_enabled:
            return

        if self.is_rate_limited:
            return

        self.next_matchmaking = asyncio.get_running_loop().time() + delay

    def _task_callback(self, task: Task[None]) -> None:
        game = self.tasks.pop(task)
        self.correspondence_resume_in_flight.discard(game.game_id)

        opp_id = self.game_to_opponent.pop(game.game_id, None)
        if opp_id and opp_id not in self.game_to_opponent.values():
            self.active_opponent_ids.discard(opp_id)
        # --- ОЧИСТКА SKILL LEVEL ---
        if game.game_id in self.skill_levels:
            del self.skill_levels[game.game_id]
            self._save_skill_levels()
        # ----------------------------

        if game.game_id == self.current_matchmaking_game_id:
            self.matchmaking.on_game_finished(game.was_aborted)
            self.current_matchmaking_game_id = None

        if game.ejected_tournament in self.tournaments:
            self.tournaments[game.ejected_tournament].cancel()
            del self.tournaments[game.ejected_tournament]
            print(f'Ignoring tournament "{game.ejected_tournament}" after failure to start the game.')

        self._set_next_matchmaking(self.config.matchmaking.delay)
        self.changed_event.set()

    async def _start_game(self, game_event: dict[str, Any]) -> None:
        if self.reserved_game_spots > 0:
            self.reserved_game_spots -= 1

        if "tournamentId" in game_event and game_event["tournamentId"] not in self.tournaments:
            tournament_info = await self.api.get_tournament_info(game_event["tournamentId"])
            tournament = Tournament.from_tournament_info(tournament_info)
            tournament.end_task = asyncio.create_task(self._tournament_end_task(tournament))
            self.tournaments[tournament.id_] = tournament
            print(f'External joined tournament "{tournament.name}" detected.')

        game = Game(
            self.api,
            self.config,
            self.username,
            game_event["id"],
            game_manager=self,
            skill_level=self.get_skill_level(game_event["id"]),
        )
        players = game_event.get("players") or {}
        white = players.get("white") or game_event.get("white") or {}
        black = players.get("black") or game_event.get("black") or {}
        bot = self.username.lower()
        opp_id = None
        if white.get("name", "").lower() == bot:
            opp_id = (black.get("id") or black.get("name") or "").lower() or None
        elif black.get("name", "").lower() == bot:
            opp_id = (white.get("id") or white.get("name") or "").lower() or None
        if not opp_id:
            opp = game_event.get("opponent") or {}
            opp_id = (opp.get("id") or opp.get("username") or opp.get("name") or "").lower() or None
        if opp_id:
            self.active_opponent_ids.add(opp_id)
            self.game_to_opponent[game_event["id"]] = opp_id
        task = asyncio.create_task(game.run())
        task.add_done_callback(self._task_callback)
        self.tasks[task] = game

    def _get_next_challenge(self) -> Challenge | None:
        if not self.open_challenges:
            return

        if self.is_busy:
            return

        return self.open_challenges.popleft()

    async def _accept_challenge(self, challenge: Challenge) -> None:
        if await self.api.accept_challenge(challenge.challenge_id):
            self.reserved_game_spots += 1

    async def _check_matchmaking(self) -> None:
        self.next_matchmaking = None
        self.is_rate_limited = False

        if self.current_matchmaking_game_id:
            return

        if self.is_busy:
            return

        challenge_response = await self.matchmaking.create_challenge()
        if challenge_response is None:
            self._set_next_matchmaking(1)
            return

        if challenge_response.success:
            self.reserved_game_spots += 1
            self.current_matchmaking_game_id = challenge_response.challenge_id
            return

        if challenge_response.no_opponent:
            self._set_next_matchmaking(self.config.matchmaking.delay)
        elif challenge_response.has_reached_rate_limit:
            wait_seconds = 3600 if challenge_response.wait_seconds is None else challenge_response.wait_seconds
            self._set_next_matchmaking(wait_seconds)
            print(f"Matchmaking has reached rate limit, next attempt at {get_future_timestamp(wait_seconds)}.")
            self.is_rate_limited = True
        elif challenge_response.is_misconfigured:
            print("Matchmaking stopped due to misconfiguration.")
            self.stop_matchmaking()
        else:
            self._set_next_matchmaking(1)

    def _get_next_challenge_request(self) -> ChallengeRequest | None:
        if not self.challenge_requests:
            return

        if self.is_busy:
            return

        return self.challenge_requests.popleft()

    def _get_next_started_game_event(self) -> dict[str, Any] | None:
        if not self.started_game_events:
            return

        if len(self.tasks) >= self.config.challenge.concurrency:
            print("Max number of concurrent games exceeded. Ignoring already started game for now.")
            return

        return self.started_game_events.popleft()

    def _get_next_tournament_to_join(self) -> Tournament | None:
        if not self.tournaments_to_join:
            return

        if self.is_busy:
            return

        return self.tournaments_to_join.popleft()

    async def _create_challenge(self, challenge_request: ChallengeRequest) -> None:
        print(f"Challenging {challenge_request.opponent_username} ...")
        response = await self.challenger.create(challenge_request)

        if response.success:
            self.reserved_game_spots += 1
        elif response.has_reached_rate_limit:
            if response.wait_seconds is not None:
                print(f"Don't create new challenges before {get_future_timestamp(response.wait_seconds)}!")
            if self.challenge_requests:
                print("Challenge queue cleared due to rate limiting.")
                self.challenge_requests.clear()
        elif challenge_request in self.challenge_requests:
            print(f"Challenges against {challenge_request.opponent_username} removed from queue.")
            while challenge_request in self.challenge_requests:
                self.challenge_requests.remove(challenge_request)
