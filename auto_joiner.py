import requests
import time
import os
import sys
import json # Добавлено для правильного чтения формата от Lichess
from datetime import datetime, timezone

LICHESS_TOKEN = os.environ.get("LICHESS_TOKEN")
CLUB_ID = "mrcoachbot-club-play-learn-get-roasted" 
# не забудьте аккаунты личесс с титулом BOT не могут создавать турниры, так же в личесс апи нужны разрешения на создания турниров и так же админ клуба (для создания турниров)
# если нет такого клуба оставьте такой какой есть или найдите другой :)

if not LICHESS_TOKEN:
    print("❌ КРИТИЧЕСКАЯ ОШИБКА: Переменная LICHESS_TOKEN не найдена!")
    sys.exit(1)

HEADERS = {"Authorization": f"Bearer {LICHESS_TOKEN}"}

def check_and_join():
    url = f"https://lichess.org/api/team/{CLUB_ID}/arena"
    try:
        response = requests.get(url, headers=HEADERS, timeout=10)
        response.raise_for_status()
        
        tournaments = []
        for line in response.text.splitlines():
            if line.strip():
                tournaments.append(json.loads(line))
                
    except Exception as e:
        print(f"[Разведчик] Ошибка получения турниров: {e}")
        return

    print(f"[Разведчик] Найдено турниров в API: {len(tournaments)}")
    now = datetime.now(timezone.utc)
    joined_count = 0

    for tour in tournaments:
        tour_name = tour.get("fullName", "Без названия")
        
        # Проверяем, не начался ли турнир (берем только будущие)
        starts_at = tour.get("startsAt")
        if starts_at:
            if isinstance(starts_at, int):
                start_time = datetime.fromtimestamp(starts_at / 1000, tz=timezone.utc)
            else:
                # На всякий случай оставляем поддержку строкового формата
                start_time = datetime.fromisoformat(starts_at.replace("Z", "+00:00"))
                
            if start_time < now: 
                # Турнир уже начался, молча пропускаем
                continue

        tour_id = tour["id"]
        
        # Просто пытаемся зайти. Lichess сам скажет, можно боту или нет.
        join_url = f"https://lichess.org/api/tournament/{tour_id}/join"
        try:
            join_resp = requests.post(join_url, headers=HEADERS, timeout=10)
            
            if join_resp.status_code == 200:
                print(f"[Разведчик] ✅ Успешно записались в: {tour_name}")
                joined_count += 1
            elif join_resp.status_code == 403:
                print(f"[Разведчик] ⛔ Отказ: боты запрещены в '{tour_name}' (403)")
            elif join_resp.status_code == 400:
                print(f"[Разведчик] ⏭️ Уже участвуем или нельзя войти: {tour_name} (400)")
            else:
                print(f"[Разведчик] ❌ Ошибка входа в {tour_name}: {join_resp.status_code} {join_resp.text}")
        except Exception as e:
            print(f"[Разведчик] Ошибка запроса: {e}")
            
        time.sleep(2) # Пауза между запросами к API

    print(f"\n[Разведчик] Работа окончена. Записались в турниров: {joined_count}")

if __name__ == "__main__":
    print("[Разведчик] Запущен. Проверяю турниры...")
    check_and_join()
    print("[Разведчик] Завершил работу и ушел спать.")
