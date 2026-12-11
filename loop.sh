#!/bin/bash
# Долгий запуск по расписанию: пост каждые полчаса (в :05 и :35 по часам)
# с 8:05 до 22:05 по Белграду, но не дольше 5,5 часов за один запуск.
# Так бот не зависит от того, что GitHub пропускает частые расписания.
END=$(( $(date +%s) + 330 * 60 ))
FAILS=0
while true; do
  HM=$(TZ=Europe/Belgrade date +%H%M)
  if [ "$HM" -lt 0800 ] || [ "$HM" -gt 2210 ]; then
    echo "По Белграду $HM, вне времени постов. Заканчиваю."
    break
  fi
  # Свежее состояние: что уже опубликовали другие запуски.
  git pull -q --rebase origin main || { git rebase --abort 2>/dev/null; git reset -q --hard origin/main; }
  if MIN_GAP_MINUTES=20 python bot.py; then
    FAILS=0
  else
    FAILS=$((FAILS + 1))
    echo "Запуск бота не удался ($FAILS подряд)."
  fi
  bash save_state.sh || true
  [ "$FAILS" -ge 3 ] && { echo "Три ошибки подряд, останавливаюсь."; exit 1; }
  # Ждём до следующего :05 или :35.
  NOW=$(date +%s)
  MIN=$(date -u +%M); MIN=$((10#$MIN)); SEC=$(date -u +%S); SEC=$((10#$SEC))
  if [ "$MIN" -lt 5 ]; then WAIT=$(( (5 - MIN) * 60 - SEC ))
  elif [ "$MIN" -lt 35 ]; then WAIT=$(( (35 - MIN) * 60 - SEC ))
  else WAIT=$(( (65 - MIN) * 60 - SEC )); fi
  if [ $(( NOW + WAIT )) -gt "$END" ]; then
    echo "Время этого запуска вышло, дальше продолжит следующий."
    break
  fi
  echo "Следующий пост через $((WAIT / 60)) мин."
  sleep "$WAIT"
done
