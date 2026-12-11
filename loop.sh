#!/bin/bash
# Долгий запуск по расписанию: пост ровно в :00 и :30 по Белграду
# с 8:00 до 22:00, но не дольше 5,5 часов за один запуск.
# Бот готовит пост за несколько минут до срока и отправляет его точно вовремя.
# Так он не зависит от того, что GitHub пропускает частые расписания.
END=$(( $(date +%s) + 330 * 60 ))
FAILS=0
while true; do
  NOW=$(date +%s)
  # Ближайшие :00 или :30, до которых осталось хотя бы 4 минуты на подготовку.
  TARGET=$(( (NOW + 240 + 1799) / 1800 * 1800 ))
  HM=$(TZ=Europe/Belgrade date -d "@$TARGET" +%H%M)
  while [ "$HM" -lt 0800 ]; do
    TARGET=$((TARGET + 1800)); HM=$(TZ=Europe/Belgrade date -d "@$TARGET" +%H%M)
  done
  if [ "$HM" -gt 2200 ]; then
    echo "Сегодня посты закончились (последний в 22:00 по Белграду)."
    break
  fi
  if [ "$TARGET" -gt "$END" ]; then
    echo "Время этого запуска вышло, следующий пост опубликует следующий запуск."
    break
  fi
  WAIT=$(( TARGET - 180 - $(date +%s) ))
  echo "Следующий пост в $(TZ=Europe/Belgrade date -d "@$TARGET" +%H:%M) по Белграду."
  [ "$WAIT" -gt 0 ] && sleep "$WAIT"
  # Свежее состояние: что уже опубликовали другие запуски.
  git pull -q --rebase origin main || { git rebase --abort 2>/dev/null; git reset -q --hard origin/main; }
  if POST_AT=$TARGET MIN_GAP_MINUTES=20 python bot.py; then
    FAILS=0
  else
    FAILS=$((FAILS + 1))
    echo "Запуск бота не удался ($FAILS подряд)."
  fi
  bash save_state.sh || true
  [ "$FAILS" -ge 3 ] && { echo "Три ошибки подряд, останавливаюсь."; exit 1; }
done
