import requests
import time
import os
from datetime import datetime, timezone

LICHESS_TOKEN = os.environ.get("LICHESS_TOKEN")
CLUB_ID = "zipfile_chess_bot" # Замените на ID вашего клуба, запуск автомотического создания турниров https://github.com/mmaxnsk-glitch/lichess-tournament-creator
# не забудьте аккаунты личесс с титулом BOT не могут создавать турниры, так же в личесс апи нужны разрешения на создания турниров и так же админ клуба (для создания турниров)
# если нет такого клуба оставьте такой какой есть или найдите другой :)
HEADERS = {"Authorization": f"Bearer {LICHESS_TOKEN}"}

def check_and_join():
    url = f"https://lichess.org/api/team/{CLUB_ID}/arena"
    try:
        response = requests.get(url, headers=HEADERS, timeout=10)
        response.raise_for_status()
        tournaments = response.json()
    except Exception as e:
        print(f"[Разведчик] Ошибка получения турниров: {e}")
        return

    now = datetime.now(timezone.utc)
    joined_count = 0

    for tour in tournaments:
        # Проверяем, разрешены ли боты
        if not tour.get("conditions", {}).get("bots", False):
            continue

        # Проверяем, не начался ли турнир (берем только будущие)
        starts_at = tour.get("startsAt")
        if starts_at:
            start_time = datetime.fromisoformat(starts_at.replace("Z", "+00:00"))
            if start_time < now: # Если турнир уже начался, пропускаем
                continue

        tour_id = tour["id"]
        tour_name = tour["fullName"]
        
        # Пытаемся присоединиться
        join_url = f"https://lichess.org/api/tournament/{tour_id}/join"
        try:
            join_resp = requests.post(join_url, headers=HEADERS, timeout=10)
            if join_resp.status_code == 200:
                print(f"[Разведчик] ✅ Успешно записались в: {tour_name}")
                joined_count += 1
            elif join_resp.status_code == 400:
                pass # Скорее всего, уже записаны
            else:
                print(f"[Разведчик] ❌ Ошибка входа в {tour_name}: {join_resp.text}")
        except Exception as e:
            print(f"[Разведчик] Ошибка запроса: {e}")
            
        time.sleep(2) # Пауза между запросами к API

    print(f"[Разведчик] Работа окончена. Записались в турниров: {joined_count}")

if __name__ == "__main__":
    print("[Разведчик] Запущен. Проверяю турниры...")
    check_and_join()
    print("[Разведчик] Завершил работу и ушел спать.")
