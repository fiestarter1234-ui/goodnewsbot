#!/bin/bash
# Сохраняет posted.json в репозиторий, чтобы бот помнил, что уже опубликовал.
if git diff --quiet posted.json; then
  echo "Нового нет, сохранять нечего."
  exit 0
fi
git add posted.json
git commit -q -m "Опубликованы новые новости"
for i in 1 2 3 4 5; do
  if git pull -q --rebase origin main && git push -q; then
    echo "Сохранил posted.json."
    exit 0
  fi
  git rebase --abort 2>/dev/null
  sleep 5
done
echo "Не смог сохранить posted.json."
exit 1
