# Автоподписчик выводов (exchange/signer.py)

Полностью автоматический контур вывода: человек НЕ является подписантом.
Подписчик — отдельный процесс (на практике отдельная машина в LAN), у которого
есть: signer-токен (env `VC_EXCHANGE_SIGNER_TOKEN`), сид VC-депозитных адресов
и (в авторежиме USDT) seed ed25519 горячего кошелька + solders.

## Контур

1. Опрос сервера: `GET /admin/withdrawals?state=blocked`, затем `state=queued`
   (signer-токен в заголовке `X-Auth-Token`).
2. Политика (`config.policy`), всё в единицах движка (USDT — 1e-10, VC — целые):
   * `per_withdraw_max_usdt` / `per_withdraw_max_vc` — лимит одного вывода;
   * `per_user_day_max_usdt` / `per_user_day_max_vc` — дневной лимит (UTC-сутки);
   * `max_withdrawals_per_hour` — общая скорость подписчика;
   * `new_address_cooldown_hours` — первый вывод на новый адрес получает паузу
     безопасности (адрес с first_seen хранится в state-БД подписчика);
   * `emergency_stop_file` — файл-рубильник: пока существует, подписчик
     бездействует. Снятие рубильника — единственная ручная операция.
3. Не прошёл политику -> `POST /admin/withdrawal/{id}/block {reason}` (русская
   причина видна пользователю в `GET /withdrawals`) + запись в `alert_log`.
   После снятия триггера (прошло время cooldown, кончились лимиты дня/часа,
   удалён рубильник) тот же вывод проходит при следующем цикле.
4. Прошёл -> broadcast: VC — сборка через `/api/tx_unsigned`, подпись ML-DSA,
   `POST /api/tx`; Solana — solders-подпись SPL TransferChecked (нужны
   `allow_sign=true` + env `VC_EXCHANGE_ALLOW_SIGN=1`) и `sendTransaction` ->
   `POST /admin/withdrawal/{id}/mark-sent {tx}` signer-токеном.

## Разделение доверия

* Веб-сервер (без ключей): не может ни подписать, ни `mark-sent` — у него нет
  signer-токена и seed-файлов; админ-токен сервера и signer-токен — РАЗНЫЕ.
* `mark-sent`/`block` принимают admin- или signer-токен; `reserve-add` —
  только admin; пользовательские эндпоинты — session-токен ML-DSA login.
* Комиссии сделок накапливаются на служебном счёте `reserve` (аудит-журнал,
  kind=`reserve`); пополняется только `admin.py reserve-add`; не тратится ничем.

## Запуск

```bash
export VC_EXCHANGE_SIGNER_TOKEN=$(python -c "import secrets;print(secrets.token_hex(32))")
python exchange/signer.py --config exchange/config.json          # цикл
python exchange/signer.py --config exchange/config.json --once   # один проход
touch emergency_stop.flag                                        # рубильник
```
