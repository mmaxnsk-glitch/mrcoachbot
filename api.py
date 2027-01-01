import asyncio
import json
import logging
import time
import os
from typing import Any

import aiohttp
from tenacity import before_sleep_log, retry, retry_if_exception_type, wait_fixed

from botli_dataclasses import ApiChallengeResponse, ChallengeRequest
from config import Config
from enums import DeclineReason, Variant

logger = logging.getLogger(__name__)
BASIC_RETRY_CONDITIONS = {
    "retry": retry_if_exception_type((aiohttp.ClientError, TimeoutError)),
    "wait": wait_fixed(5.0),
    "before_sleep": before_sleep_log(logger, logging.DEBUG),
}
JSON_RETRY_CONDITIONS = {
    "retry": retry_if_exception_type((aiohttp.ClientError, json.JSONDecodeError, TimeoutError)),
    "wait": wait_fixed(5.0),
    "before_sleep": before_sleep_log(logger, logging.DEBUG),
}
GAME_STREAM_RETRY_CONDITIONS = {
    "retry": retry_if_exception_type((aiohttp.ClientError, json.JSONDecodeError, TimeoutError)),
    "wait": wait_fixed(1.0),
    "before_sleep": before_sleep_log(logger, logging.DEBUG),
}
MOVE_RETRY_CONDITIONS = {
    "retry": retry_if_exception_type((aiohttp.ClientError, TimeoutError)),
    "wait": wait_fixed(1.0),
    "before_sleep": before_sleep_log(logger, logging.DEBUG),
}
STREAM_TIMEOUT = aiohttp.ClientTimeout(sock_connect=5.0, sock_read=9.0)


class API:
    def __init__(self, config: Config) -> None:
        self.lichess_session = aiohttp.ClientSession(
            config.url,
            headers={"Authorization": f"Bearer {config.token}", "User-Agent": f"BotLi/{config.version}"},
            timeout=aiohttp.ClientTimeout(total=5.0),
        )
        self.external_session = aiohttp.ClientSession(headers={"User-Agent": f"BotLi/{config.version}"})


    @retry(**JSON_RETRY_CONDITIONS)
    async def get_account_playing(self) -> list[dict[str, Any]]:
        async with self.lichess_session.get(
            "https://lichess.org/api/account/playing"
        ) as response:
            if response.status != 200:
                return []
            data = await response.json()
            return data.get("nowPlaying", [])
        
    async def query_llm(
        self,
        user_text: str,
        system_prompt: str,
        history: list[dict[str, str]] | None = None,
        max_tokens: int = 60,
        timeout_sec: float = 12.0,
        max_chars: int | None = 135,
    ) -> str | None:
        messages: list[dict[str, str]] = [{"role": "system", "content": system_prompt}]
        if history:
            messages.extend(history[-6:])
        messages.append({"role": "user", "content": user_text})

        try:
            async with self.external_session.post(
                "http://localhost:11434/v1/chat/completions",
                json={
                    "model": "qwen2.5:3b",
                    "messages": messages,
                    "max_tokens": max_tokens,
                    "temperature": 0.45,
                    "frequency_penalty": 0.7,
                    "presence_penalty": 0.3,
                },
                timeout=aiohttp.ClientTimeout(total=timeout_sec),
            ) as response:
                response.raise_for_status()
                data = await response.json()
                content = data["choices"][0]["message"]["content"].strip()
                if not content:
                    return None
                return content[:max_chars] if max_chars is not None else content
        except (aiohttp.ClientError, asyncio.TimeoutError, KeyError, IndexError, json.JSONDecodeError) as e:
            print(f"LLM error: {e}")
            return None
    
    async def query_gemini(
        self,
        user_text: str,
        system_prompt: str,
        history: list[dict[str, str]] | None = None,
        max_tokens: int = 2048,
        timeout_sec: float = 30.0,
        max_chars: int | None = 380,
    ) -> str | None:
        api_key = os.environ.get("GEMINI_API_KEY")
        if not api_key:
            print("Gemini: GEMINI_API_KEY not set, skipping.")
            return None

        model = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")

        messages: list[dict[str, str]] = [{"role": "system", "content": system_prompt}]
        if history:
            messages.extend(history[-6:])
        messages.append({"role": "user", "content": user_text})

        try:
            async with self.external_session.post(
                "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"},
                json={
                    "model": model,
                    "messages": messages,
                    "max_tokens": max_tokens,
                    "temperature": 0.45,
                },
                timeout=aiohttp.ClientTimeout(total=timeout_sec),
            ) as response:
                if response.status != 200:
                    error_text = await response.text()
                    print(f"Gemini HTTP {response.status}: {error_text[:300]}")
                    return None
                data = await response.json()
                message = data["choices"][0]["message"]
                content = (message.get("content") or "").strip()
                if not content:
                    print("Gemini: empty content (thinking may have used max_tokens).")
                    return None
                return content[:max_chars] if max_chars is not None else content
        except (aiohttp.ClientError, asyncio.TimeoutError, KeyError, IndexError, json.JSONDecodeError) as e:
            print(f"Gemini error: {e}")
            return None
    
    async def __aenter__(self) -> "API":
        return self

    async def __aexit__(self, *_) -> None:
        await self.close()

    async def send_pm_via_twink(self, username: str, text: str) -> bool:
        twink_token = os.environ.get("PM_TWINK_TOKEN")
        # Пробуем передать токен бота как destToken для подтверждения связи
        bot_token = self.lichess_session.headers.get("Authorization", "").replace("Bearer ", "")
        
        if not twink_token:
            print("❌ Ошибка: PM_TWINK_TOKEN не найден!")
            return False

        try:
            async with aiohttp.ClientSession(
                headers={
                    "Authorization": f"Bearer {twink_token}",
                    "User-Agent": "MrCoachBot-PM-Sender/1.0"
                }
            ) as session:
                # Добавляем destToken (токен бота) в данные
                payload = {
                    "text": text,
                    "destToken": bot_token 
                }
                async with session.post(
                    f"https://lichess.org/inbox/{username}",
                    data=payload,
                    timeout=aiohttp.ClientTimeout(total=5.0)
                ) as response:
                    if response.status != 200:
                        error_text = await response.text()
                        print(f"❌ Ошибка PM (Код {response.status}): {error_text[:500]}")
                        return False
                    print(f"✅ PM успешно отправлено игроку {username}!")
                    return True
        except Exception as e:
            print(f"❌ Сеть при отправке PM: {e}")
            return False

    async def create_challenge(
        self, challenge_request: ChallengeRequest, queue: asyncio.Queue[ApiChallengeResponse]
    ) -> None:
        try:
            async with self.lichess_session.post(
                f"/api/challenge/{challenge_request.opponent_username}",
                data={
                    "rated": "true" if challenge_request.rated else "false",
                    "clock.limit": challenge_request.initial_time,
                    "clock.increment": challenge_request.increment,
                    "color": challenge_request.color,
                    "variant": challenge_request.variant,
                    "keepAliveStream": "true",
                },
                timeout=aiohttp.ClientTimeout(total=challenge_request.timeout),
            ) as response:
                if response.status != 200:
                    json_response: dict[str, Any] = await response.json()
                    queue.put_nowait(
                        ApiChallengeResponse(
                            error=json_response.get("error"),
                            invalid_initial="clock.limit" in json_response,
                            invalid_increment="clock.increment" in json_response,
                            has_reached_rate_limit=response.status == 429,
                            wait_seconds=json_response.get("ratelimit", {}).get("seconds"),
                        )
                    )
                    return

                async for line in response.content:
                    if not line.strip():
                        continue

                    data: dict[str, Any] = json.loads(line)
                    queue.put_nowait(
                        ApiChallengeResponse(
                            challenge_id=data.get("id"),
                            was_accepted=data.get("done") == "accepted",
                            was_declined=data.get("done") == "declined",
                        )
                    )

        except (aiohttp.ClientError, json.JSONDecodeError) as e:
            queue.put_nowait(ApiChallengeResponse(error=str(e)))
        except TimeoutError:
            queue.put_nowait(ApiChallengeResponse(has_timed_out=True))
    
    def append_user_agent(self, username: str) -> None:
        self.lichess_session.headers["User-Agent"] += f" user:{username}"
        self.external_session.headers["User-Agent"] += f" user:{username}"

    async def close(self) -> None:
        await self.lichess_session.close()
        await self.external_session.close()

    @retry(**BASIC_RETRY_CONDITIONS)
    async def abort_game(self, game_id: str) -> bool:
        try:
            async with self.lichess_session.post(f"/api/bot/game/{game_id}/abort") as response:
                response.raise_for_status()
                return True
        except aiohttp.ClientResponseError as e:
            print(e)
            return False

    @retry(**JSON_RETRY_CONDITIONS)
    async def accept_challenge(self, challenge_id: str) -> bool:
        async with self.lichess_session.post(f"/api/challenge/{challenge_id}/accept") as response:
            json_response = await response.json()
            if "error" in json_response:
                print(f'Challenge "{challenge_id}" could not be accepted: {json_response["error"]}')
                return False
            return True

    @retry(**BASIC_RETRY_CONDITIONS)
    async def cancel_challenge(self, challenge_id: str) -> bool:
        try:
            async with self.lichess_session.post(f"/api/challenge/{challenge_id}/cancel") as response:
                response.raise_for_status()
                return True
        except aiohttp.ClientResponseError as e:
            print(e)
            return False

    @retry(**BASIC_RETRY_CONDITIONS)
    async def claim_draw(self, game_id: str) -> bool:
        try:
            async with self.lichess_session.post(f"https://lichess.org/api/bot/game/{game_id}/claim-draw") as response:
                response.raise_for_status()
                return True
        except aiohttp.ClientResponseError as e:
            print(e)
            return False

    @retry(**BASIC_RETRY_CONDITIONS)
    async def claim_victory(self, game_id: str) -> bool:
        try:
            async with self.lichess_session.post(f"/api/bot/game/{game_id}/claim-victory") as response:
                response.raise_for_status()
                return True
        except aiohttp.ClientResponseError as e:
            print(e)
            return False

    @retry(**BASIC_RETRY_CONDITIONS)
    async def add_time(self, game_id: str, seconds: int) -> bool:
        """Добавляет время игроку (сопернику бота)."""
        try:
           async with self.lichess_session.post(f"/api/round/{game_id}/add-time/{seconds}") as response:
                response.raise_for_status()
                return True
        except aiohttp.ClientResponseError as e:
            print(f"Add time error: {e}")
            return False

    @retry(**JSON_RETRY_CONDITIONS)
    async def create_study(self, name: str, pgn: str, puzzles: list[str] = [], summary_text: str = "") -> str | None:
        """Создает Lichess Study, импортирует Summary, партию и задачи из зевков."""
        # 1. Создаем пустую студию
        create_payload = {
            "name": name, "visibility": "unlisted", "computer": "everyone",
            "explorer": "everyone", "shareable": "everyone", "cloneable": "everyone", "chat": "everyone",
        }
        try:
            async with self.lichess_session.post("/api/study", json=create_payload) as response:
                if response.status != 200:
                    print(f"❌ Ошибка создания студии: {await response.text()}")
                    return None
                json_response = await response.json()
                study_id = json_response.get("id")
                study_url = json_response.get("url")
                if not study_url and study_id:
                    study_url = f"https://lichess.org/study/{study_id}"
                print(f"✅ Студия создана: {study_url}")
        except Exception as e:
            print(f"Create study error: {e}")
            return None

        # 2. Импортируем текстовую главу (Game Summary)
        if summary_text:
            summary_pgn = (
                f'[Event "Game Summary"]\n[Site "MrCoachBot"]\n[Date "????.??.??"]\n'
                f'[Round "-"]\n[White "Analysis"]\n[Black "Analysis"]\n[Result "*"]\n'
                f'[FEN "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"]\n\n'
                f'{{{summary_text}}}\n*\n'
            )
            try:
                async with self.lichess_session.post(
                    f"/api/study/{study_id}/import-pgn", 
                    data={"pgn": summary_pgn, "name": "Game Summary"}
                ) as response:
                    if response.status != 200:
                        print(f"❌ Ошибка импорта Summary: {await response.text()}")
                    else:
                        print("✅ Summary успешно добавлен!")
            except Exception as e:
                print(f"Import Summary error: {e}")

        # 3. Импортируем основную партию
        try:
            async with self.lichess_session.post(f"/api/study/{study_id}/import-pgn", data={"pgn": pgn, "name": "Game Review"}) as response:
                if response.status != 200:
                    print(f"❌ Ошибка импорта партии: {await response.text()}")
                else:
                    print("✅ Партия успешно добавлена!")
        except Exception as e:
            print(f"Import PGN error: {e}")

        # 4. Импортируем задачи (Puzzles)
        if puzzles:
            print(f"DEBUG: Импортируем {len(puzzles)} задач...")
            for i, fen in enumerate(puzzles):
                puzzle_pgn = (
                    f'[Event "Puzzle {i+1}"]\n[Site "MrCoachBot"]\n[Date "????.??.??"]\n'
                    f'[Round "-"]\n[White "Find the best move"]\n[Black "Find the best move"]\n[Result "*"]\n'
                    f'[FEN "{fen}"]\n[SetUp "1"]\n\n*\n'
                )
                try:
                    async with self.lichess_session.post(
                        f"/api/study/{study_id}/import-pgn", 
                        data={"pgn": puzzle_pgn, "name": f"Puzzle #{i+1}"}
                    ) as response:
                        if response.status != 200:
                            print(f"❌ Ошибка импорта задачи {i+1}: {await response.text()}")
                        else:
                            print(f"✅ Задача {i+1} успешно добавлена!")
                except Exception as e:
                    print(f"Import puzzle error: {e}")
                
                await asyncio.sleep(1.5) 

        return study_url

    @retry(**BASIC_RETRY_CONDITIONS)
    async def decline_challenge(self, challenge_id: str, reason: DeclineReason) -> bool:
        try:
            async with self.lichess_session.post(
                f"/api/challenge/{challenge_id}/decline", data={"reason": reason}
            ) as response:
                response.raise_for_status()
                return True
        except aiohttp.ClientResponseError as e:
            print(e)
            return False

    async def download_blacklist(self, url: str) -> list[str] | None:
        try:
            async with self.external_session.get(url, timeout=aiohttp.ClientTimeout(total=5.0)) as response:
                response.raise_for_status()
                return (await response.text()).splitlines()
        except aiohttp.ClientError as e:
            print(f"Error downloading blacklist: {e}")
        except TimeoutError:
            print("Error downloading blacklist: Request timed out.")

    @retry(**JSON_RETRY_CONDITIONS)
    async def get_account(self) -> dict[str, Any]:
        async with self.lichess_session.get("/api/account") as response:
            json_response = await response.json()
            if "error" in json_response:
                raise RuntimeError(f"Account error: {json_response['error']}")
            return json_response

    async def get_chessdb_eval(self, fen: str, best_move: bool, timeout: int) -> dict[str, Any] | None:
        try:
            async with self.external_session.get(
                "http://www.chessdb.cn/cdb.php",
                params={"action": "querypv", "board": fen, "json": 1, "stable": int(best_move)},
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as response:
                response.raise_for_status()
                return await response.json()
        except (aiohttp.ClientError, json.JSONDecodeError) as e:
            print(f"ChessDB: {e}")
        except TimeoutError:
            print(f"ChessDB: Timed out after {timeout} second(s).")

    async def get_cloud_eval(self, fen: str, variant: Variant, timeout: int) -> dict[str, Any] | None:
        try:
            async with self.lichess_session.get(
                "/api/cloud-eval", params={"fen": fen, "variant": variant}, timeout=aiohttp.ClientTimeout(total=timeout)
            ) as response:
                if response.status == 404:
                    return
                response.raise_for_status()
                return await response.json()
        except (aiohttp.ClientError, json.JSONDecodeError) as e:
            print(f"Cloud: {e}")
        except TimeoutError:
            print(f"Cloud: Timed out after {timeout} second(s).")

    async def get_egtb(self, fen: str, variant: str, timeout: int) -> dict[str, Any] | None:
        try:
            async with self.external_session.get(
                f"https://tablebase.lichess.ovh/{variant}",
                params={"fen": fen},
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as response:
                response.raise_for_status()
                return await response.json()
        except (aiohttp.ClientError, json.JSONDecodeError) as e:
            print(f"EGTB: {e}")
        except TimeoutError:
            print(f"EGTB: Timed out after {timeout} second(s).")

    @retry(**JSON_RETRY_CONDITIONS)
    async def get_event_stream(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        async with self.lichess_session.get("/api/stream/event", timeout=STREAM_TIMEOUT) as response:
            async for line in response.content:
                if line.strip():
                    queue.put_nowait(json.loads(line))

    @retry(**GAME_STREAM_RETRY_CONDITIONS)
    async def get_game_stream(self, game_id: str, queue: asyncio.Queue[dict[str, Any]]) -> None:
        async with self.lichess_session.get(f"/api/bot/game/stream/{game_id}", timeout=STREAM_TIMEOUT) as response:
            async for line in response.content:
                if line.strip():
                    queue.put_nowait(json.loads(line))

    @retry(**JSON_RETRY_CONDITIONS)
    async def get_online_bots(self) -> list[dict[str, Any]]:
        async with self.lichess_session.get("/api/bot/online", timeout=STREAM_TIMEOUT) as response:
            return [json.loads(line) async for line in response.content if line.strip()]

    async def get_opening_explorer(
        self, username: str, fen: str, variant: Variant, color: str, modes: str | None, speeds: str | None, timeout: int
    ) -> dict[str, Any] | None:
        if username == "masters":
            url = "https://explorer.lichess.ovh/masters"
            params = {"fen": fen, "topGames": 0}
        else:
            url = "https://explorer.lichess.ovh/player"
            params = {"player": username, "variant": variant, "fen": fen, "color": color, "recentGames": 0}
            if speeds:
                params["speeds"] = speeds
            if modes:
                params["modes"] = modes

        try:
            async with self.external_session.get(
                url, params=params, timeout=aiohttp.ClientTimeout(total=timeout)
            ) as response:
                response.raise_for_status()
                async for line in response.content:
                    if line.strip():
                        return json.loads(line)
        except (aiohttp.ClientError, json.JSONDecodeError) as e:
            print(f"Explore: {e}")
        except TimeoutError:
            print(f"Explore: Timed out after {timeout} second(s).")

    @retry(**JSON_RETRY_CONDITIONS)
    async def get_token_scopes(self, token: str) -> str:
        async with self.lichess_session.post("/api/token/test", data=token) as response:
            json_response = await response.json()
            return json_response[token]["scopes"]

    @retry(**JSON_RETRY_CONDITIONS)
    async def get_tournament_info(self, tournament_id: str) -> dict[str, Any]:
        async with self.lichess_session.get(f"/api/tournament/{tournament_id}") as response:
            return await response.json()

    @retry(**JSON_RETRY_CONDITIONS)
    async def get_user_status(self, username: str) -> dict[str, Any]:
        async with self.lichess_session.get("/api/users/status", params={"ids": username}) as response:
            json_response = await response.json()
            return json_response[0]

    @retry(**JSON_RETRY_CONDITIONS)
    async def handle_takeback(self, game_id: str, accept: bool) -> bool:
        accept_str = "yes" if accept else "no"
        async with self.lichess_session.post(f"/api/bot/game/{game_id}/takeback/{accept_str}") as response:
            json_response = await response.json()
            if "error" in json_response:
                print(f"Takeback error: {json_response['error']}")
                return False
            return True

    @retry(**JSON_RETRY_CONDITIONS)
    async def join_team(self, team: str, password: str | None) -> bool:
        data = {"password": password} if password else None
        async with self.lichess_session.post(f"/team/{team.lower()}/join", data=data) as response:
            json_response = await response.json()
            if "error" in json_response:
                print(f'Joining team "{team}" failed: {json_response["error"]}')
                return False
            return True

    @retry(**JSON_RETRY_CONDITIONS)
    async def join_tournament(self, tournament_id: str, team: str | None, password: str | None) -> bool:
        data: dict[str, str] = {}
        if team:
            data["team"] = team.lower()
        if password:
            data["password"] = password
        async with self.lichess_session.post(f"/api/tournament/{tournament_id}/join", data=data) as response:
            json_response = await response.json()
            if "error" in json_response:
                print(f'Joining tournament "{tournament_id}" failed: {json_response["error"]}')
                return False
            return True

    async def ping(self) -> float:
        try:
            start_time = time.perf_counter()
            async with self.lichess_session.get("/__ping"):
                return time.perf_counter() - start_time
        except (aiohttp.ClientError, TimeoutError):
            return float("NaN")

    @retry(**BASIC_RETRY_CONDITIONS)
    async def resign_game(self, game_id: str) -> bool:
        try:
            async with self.lichess_session.post(f"/api/bot/game/{game_id}/resign") as response:
                response.raise_for_status()
                return True
        except aiohttp.ClientResponseError as e:
            print(e)
            return False

    async def send_chat_message(self, game_id: str, room: str, text: str) -> bool:
        if len(text) > 140:
            print(f'Chat message "{text}" is too long: {len(text)}/140 characters.')
            return False
        try:
            async with self.lichess_session.post(
                f"/api/bot/game/{game_id}/chat",
                data={"room": room, "text": text},
                timeout=aiohttp.ClientTimeout(total=1.0),
            ) as response:
                response.raise_for_status()
                return True
        except (aiohttp.ClientError, TimeoutError):
            return False

    @retry(**MOVE_RETRY_CONDITIONS)
    async def send_move(self, game_id: str, uci_move: str, offer_draw: bool) -> bool:
        try:
            async with self.lichess_session.post(
                f"/api/bot/game/{game_id}/move/{uci_move}",
                params={"offeringDraw": "true" if offer_draw else "false"},
                timeout=aiohttp.ClientTimeout(total=1.0),
            ) as response:
                response.raise_for_status()
                return True
        except aiohttp.ClientResponseError as e:
            if 500 <= e.status <= 599:
                raise
            if e.status != 400:
                print(e)
            return False

    @retry(**BASIC_RETRY_CONDITIONS)
    async def upgrade_account(self) -> bool:
        try:
            async with self.lichess_session.post("/api/bot/account/upgrade") as response:
                response.raise_for_status()
                return True
        except aiohttp.ClientResponseError as e:
            print(e)
            return False

    @retry(**BASIC_RETRY_CONDITIONS)
    async def withdraw_tournament(self, tournament_id: str) -> bool:
        try:
            async with self.lichess_session.post(f"/api/tournament/{tournament_id}/withdraw") as response:
                response.raise_for_status()
                return True
        except aiohttp.ClientResponseError as e:
            print(e)
            return False
