import requests
import time
import os
import sys
import json # Добавлено для правильного чтения формата от Lichess
from datetime import datetime, timezone

LICHESS_TOKEN = os.environ.get("LICHESS_TOKEN")
CLUB_ID = "zipfile_chess_bot" # Замените на ID вашего клуба, запуск автомотического создания турниров https://github.com/mmaxnsk-glitch/lichess-tournament-creator
# не забудьте аккаунты личесс с титулом BOT не могут создавать турниры, так же в личесс апи нужны разрешения на создания турниров и так же админ клуба (для создания турниров)
# если нет такого клуба оставьте такой какой есть или найдите другой :)

# Проверка, что токен вообще передан (чтобы не было непонятных ошибок)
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
        print(f"\n--- Проверяем: {tour_name} ---")
        
        # 1. Проверка ботов
        bots_allowed = tour.get("conditions", {}).get("bots", False)
        print(f"Разрешены ли боты? {bots_allowed}")
        if not bots_allowed:
            print("❌ Пропуск: боты не разрешены в настройках турнира.")
            continue

        # 2. Проверка времени
        starts_at = tour.get("startsAt")
        if starts_at:
            start_time = datetime.fromisoformat(starts_at.replace("Z", "+00:00"))
            print(f"Время начала: {start_time} (Сейчас: {now})")
            if start_time < now: 
                print("❌ Пропуск: турнир уже начался.")
                continue

        tour_id = tour["id"]
        
        # 3. Попытка входа
        join_url = f"https://lichess.org/api/tournament/{tour_id}/join"
        try:
            join_resp = requests.post(join_url, headers=HEADERS, timeout=10)
            print(f"Статус ответа при попытке входа: {join_resp.status_code}")
            
            if join_resp.status_code == 200:
                print(f"[Разведчик] ✅ Успешно записались!")
                joined_count += 1
            elif join_resp.status_code == 400:
                print(f"[Разведчик] ⏭️ Уже участвуем или нельзя войти. Ответ: {join_resp.text}")
            else:
                print(f"[Разведчик] ❌ Ошибка входа: {join_resp.text}")
        except Exception as e:
            print(f"[Разведчик] Ошибка запроса: {e}")
            
        time.sleep(2)

    print(f"\n[Разведчик] Работа окончена. Записались в турниров: {joined_count}")
    
if __name__ == "__main__":
    print("[Разведчик] Запущен. Проверяю турниры...")
    check_and_join()
    print("[Разведчик] Завершил работу и ушел спать.")
