# Карта архитектуры и связей: Octet (OCT) — OctetHash v0.1

> Создана скилом `investigate-codebase` в режиме «только чтение», до первой правки.
> При расхождении с кодом — верить коду и обновлять документ. Обновлять после каждой задачи, меняющей структуру.

## 1. Как читать этот документ
Документ описывает слои проекта, направление зависимостей, консенсусные
контракты и зоны риска. Он не меняет код. Специфика Octet против HTTP-сервисов:
«эндпоинты» заменены на **контракты спеки**, а главное направление зависимостей —
не «транспорт→сервис→БД», а **спека → reference-оракул → CUDA → тесты**.

## 2. Слои и модули
- **Эксперимент закрытых платежей VC.** В `specs/shielded_pool/` Python-модель
  задаёт правила, `relation/` проверяет их на Rust, а `zkvm/` содержит программу
  доказательства и отдельную команду проверки. `prove_ssh.py` запускает этот
  эксперимент на Linux через SSH и забирает проверенный платёж и доказательство.
  Рабочие нода и кошелёк используют Tier 2.
- **Десктопный клиент.** `app/vicecity/app.py` открывает окно CustomTkinter,
  загружает кошелёк и список GPU в рабочем потоке и поэтапно строит шесть
  разделов. Форма «Перевод VC» вызывает `app/vicecity/transfers.py` для
  перевода, экранирования и раскрытия. Доступность нот проверяется по блокам
  и очереди подключённой ноды. `coast_ui.py` отвечает за воспроизведение заставки и панораму.
  Фильм `assets/coast_flight.webp` собирается отдельно скриптом
  `scripts/render_coast.py` и входит в Windows-сборку вместе с обложкой.
- **Кастодиальная биржа VC/USDT.** `exchange/` — серверный учёт (stdlib +
  dilithium-py; solders за import-guard): `engine.py` (многопользовательский
  стакан с арифметикой market_book — ledger 1e-10, сетка 1e-6, комиссия 10 б.п.
  с покупателя, fee_units копятся на системном счёте `reserve`), `store.py`
  (SQLite один писатель, append-only журнал — балансы пересчитываемы),
  `server.py` (ThreadingHTTPServer, вход ML-DSA-65 challenge/response, SSE,
  admin/signer-токены из env), `chains/vc_chain.py` (депозитные адреса из
  дерева сида `blake2b("VC/exchange-deposit"‖seed‖uid)`, 6 подтверждений;
  вывод через /api/tx_unsigned + подпись txid), `chains/solana_chain.py`
  (SPL-депозиты с memo-тегом: жёсткие mint/dest/memo/confirmed; manual packet
  по умолчанию), `signer.py` (автоподписчик с политикой и файлом-рубильником,
  docs/exchange-signer.md), `admin.py` (CLI: ключи/выводы/резерв/журнал;
  sk никогда в stdout). Клиент кошелька — `app/vicecity/exchange_client.py`.
- **Контракты (спека):** `docs/pow.md` (OctetHash v0.1), `docs/crypto.md`
  (PQ-подписи ML-DSA/SLH-DSA/ML-KEM, уровни приватности Tier 1–3),
  `docs/DIRECTION-octet.md`. Единственный источник истины по математике.
- **Reference-оракул:** `reference/octet_ref.py` — исполняемая спека,
  stdlib-only, два пути оценки (светлый из кэша / майнерский из датасета),
  профили: `FULL_SCALE` (8 ГБ, документация) и `TEST_PROFILE` (быстрые тесты).
- **GPU-солвер:** `cuda/octet.cu` + `cuda/fullscale.cuh` — этапы A/B/C
  (BLAKE2b device, cache fill, dataset expand, search) бит-в-байт сверены
  с оракулом: тест-профиль через `tests/vectors/`, полный масштаб (4 GiB,
  v0.3 genesis) через `tests/fullscale/` + `tests/verify_fullscale.py`
  (light-path верификация). Хост-API: `octet_device_count/status/selftest`.
- **Нода (Фаза 2):** `node/vice-core` — PoW light-path + ML-DSA-65
  подписи, vc1-адреса (bech32m реализован вручную: крейт bech32 0.11
  давал расходящийся checksum — поймал golden-тест Python↔Rust↔JS),
  транзакции/блоки/UTXO/validate_block (seed_block enforce, BIP-34
  height-commitment в coinbase, pinned genesis). `node/vice-node` —
  vicd: mempool, JSON-RPC (:9332), p2p (:9333), broadcast/sync.
  Тестнет = TEST_PROFILE; mainnet = FULL_SCALE 4 ГиБ (retarget — до
  запуска, gate K5). Тройной оракул: Python ≡ CUDA ≡ Rust.
- **Ворота:** `tests/test_octet_ref.py` (8 тестов: пути совпадают,
  детерминизм, re-key по блоку, tamper, target-search), `conftest.py`
  (sys.path), `scripts/dod_cuda.bat` (nvcc compile-check),
  `.github/workflows/ci.yml` (reference-tests + cuda-compile).
- **Харнес агентов:** `.agents/skills/*` (18 скилов), `orchestration/`
  (CODER→REVIEWER→GATE 2/3), `AGENTS.md`/`ONBOARDING-AGENT.md`, `specs/`.

## 3. Направление зависимостей
`docs/pow.md` → `reference/octet_ref.py` → `cuda/octet.cu` → `tests/`
Разрешённое направление — только сверху вниз. Запрещено:
- **CUDA/Rust менять reference** (reference — оракул; расхождение = баг реализации);
- **тесты подгонять под реализацию** (тест — оракул, чинится реализация);
- **менять параметры спеки из задачи** (параметры меняет только `pow-spec-review`,
  vN → vN+1);
- **вводить ECC-примитивы в консенсус** (только через `pq-crypto-review`).

## 4. Консенсусные контракты (менять запрещено без новой версии спеки)
| Контракт | Определение | Зафиксирован |
|---|---|---|
| Кэш эпохи | `cache[i] = H(cache[i-1] ‖ seed_epoch ‖ le64(i))` | pow.md §4.1 |
| Элемент датасета | цепочка из 32 родителей кэша, 4×64 Б = 256 Б | pow.md §4.2 |
| Re-key блока | `item_eff = item_base ⊕ keystream(seed_block)` | pow.md §4.3 |
| Поиск | 4096 полос × 16 раундов × 256 Б + butterfly | pow.md §5 |
| Адрес | `vc1… = Bech32m(BLAKE2b-256(ML-DSA-65 vk))` (golden-тест Python↔Rust) | crypto.md §2 |
| Уровни приватности | Tier 1 (KEM stealth) → Tier 2 (ноты без zk) → Tier 3 (PQ-SNARK, research) | crypto.md §3 |

Потребители контрактов: будущая нода на Rust (Фаза 1+), CUDA-солвер,
CI-векторы, будущие кошельки/эксплореры.

## 5. Зоны риска
- **Консенсусная детерминизм:** расхождение GPU ↔ reference тихо портит
  цепочку. Контроль: бит-в-байт векторы до кода (`cuda-kernel-dev`, фаза 2).
- **Криптография:** любой ECC-примитив = квантовая уязвимость после генезиса.
  Контроль: `pq-crypto-review` на каждое касание.
- **Подгонка параметров под бенчмарк:** параметры меняет только протокол
  `pow-spec-review`, бенч не может править спеку.
- **Секреты:** только синтетические сиды в тестах; GitHub-токены/ключи
  кошельков в логи запрещены (CWE-532).
- **Целостность оракула:** reference меняется только по протоколу версий;
  ослабление тестов/ворот запрещено (AGENTS.md §4).

## 6. Внешние потребители
- Нода на Rust (Фаза 1+): повторит формулы §4 консенсусно.
- CUDA-солвер: майнинг; пользовательские карты sm_70/sm_86/sm_120.
- CI GitHub Actions: джобы reference-tests и cuda-compile — вход в merge.
- Будущие кошельки/эксплореры: адрес `vc1…`, формат нот (Tier 2).

## 7. Зона влияния правок для текущей задачи
Текущая задача: **Фаза 1.5 — оптимизация поискового кернера** (в работе).
Замеры на RTX 3080 (все с VERIFY: PASS): v1 global-states 4252 att/s
(71 GB/s); v1-shared-1024t 543 (bank conflicts + регистровый голод —
отклонена); 3 блока/SM 2806 (спиллы — отклонена); **v2: 256 тредов x 4
полосы, состояния в регистрах, word-major shared — 4146 att/s (70 GB/s),
принята как база**. Вердикт: кернер latency-bound (сериальная цепочка
чтение 256 Б → 3 компрессии на полосу-раунд). Следующие рычаги:
cp.async staging, warp-перестройка butterfly, спека-тюнинг
LANES_PER_BLOCK (через pow-spec-review).
- Разрешено менять: `cuda/octet.cu`, `cuda/Makefile` (при необходимости),
  новый генератор векторов (`reference/octet_ref.py` — ТОЛЬКО добавить
  функцию экспорта векторов, без изменения математики),
  `tests/test_octet_ref.py` (добавить тест векторов), `logs/bench_*.log`.
- Запрещено менять: `reference/octet_ref.py` (математика), `docs/pow.md`
  (без `pow-spec-review`), `.github/workflows/ci.yml` (пороги), `AGENTS.md`.
- Контракты под защитой: раздел 4 этой карты.
