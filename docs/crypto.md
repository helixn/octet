# Octet — cryptography plan: post-quantum signatures & transaction privacy

**Status:** design decisions for v1 (Phase 1/2), recorded before any network
exists. Crypto is cheap to choose now and brutal to change later.

## 1. Threat model

| Component | Quantum threat | Action |
|---|---|---|
| Signatures (ECDSA/EdDSA) | broken (Shor) | **replace with ML-DSA** |
| Addresses derived from public keys | exposed after first spend | hashed addresses; pk revealed only at spend |
| OctetHash (PoW) | Grover = quadratic speedup only; memory-hardness unaffected | none; difficulty retargets |
| BLAKE2b primitives | quadratic speedup at most | sufficient output sizes |

## 2. Signatures (decided)

- **Primary: ML-DSA-65** (FIPS 204, module-lattice). The encoded signature
  is 3,309 bytes and the verification key is 1,952 bytes.
- **Cold-storage option: SLH-DSA-128s** (FIPS 205, stateless hash-based) for
  wallets that prefer the most conservative assumptions; larger signatures.
- **Rejected:** Falcon (floating-point signing → side-channel hazard),
  stateful XMSS/LMS (state-reuse footgun for end users).
- **Address format:** `vc1…` = Bech32m-style encoding of
  `BLAKE2b-256(ML-DSA public key)`. Public keys are revealed only when spent,
  minimizing the quantum-exposure window of every address.

## 3. Transaction privacy — three tiers

| Tier | Privacy | Quantum-safe? | Complexity |
|---|---|---|---|
| 1 — transparent payment | input references, destination commitments and amounts visible | ML-DSA | low |
| 2 — current note pool | funding visible, spend discloses note and owner | hashes + ML-DSA | medium |
| 3 — proposed shielded pool | target: hide payer, payee and value of an internal payment from chain observers | proof system and delivery scheme under research | high / research |

### Tier 1 (v1 launch)

- One-time addresses using ML-KEM were a design idea. The wallet's ordinary
  payment pays a public destination commitment supplied by the recipient.
- Amounts transparent in v1; block explorer shows flows.

### Tier 2 (implemented opening-based notes)

- The commitment is `BLAKE2b-256("vice-note" ‖ vk ‖ le64(amount) ‖ rho ‖ r)`.
  Transparent funding and change expose the total shielded in a funding payment
  after accounting for fees.
- The spend publishes the opening (verification key, amount, rho, r), commitment
  and membership information. Anyone can identify the creation of this exact note.
  The nullifier is `BLAKE2b-256("vice-nullifier" ‖ rho ‖ commitment)`.
  See [the implemented encoding](../node/vice-core/src/notes.rs).

### Tier 3 (research track)

- The [VC shielded-pool proposal and local payment model](../specs/shielded_pool/README.md)
  specify private payments and their public boundary. The [off-chain proof
  prototype](../specs/shielded_pool/zkvm/) implements local STARK generation and
  verification around the same Rust predicate used by the native cross-checks.
  On 2026-11-30 the prototype generated a succinct STARK for the synthetic
  10 VC payment with outputs of 6 and 4 VC. A separate verifier accepted the
  receipt and rejected a changed payment, a damaged seal and a truncated receipt.
  Encrypted delivery and consensus verification remain research milestones.

## 4. Prior art & differentiation

- NULL (nullnet.sh): shielded-only, Halo2 proofs — best-in-class privacy,
  **but not quantum-resistant**.
- Monero: RingCT privacy — ECC ring signatures, not quantum-resistant.
- Octet's niche: **PQ-first from genesis** — privacy tiers that never rely on
  broken-under-Shor primitives.

## 5. Implementation notes

- Rust crates (Phase 1/2): `pqcrypto-mldsa` / `pqcrypto-sphincs` (PQClean
  bindings) or RustCrypto ML-DSA when stable; ML-KEM for Tier 1 stealth.
- Reference Python cannot express ML-DSA in stdlib — signatures are exercised
  in node tests (Phase 1), the reference implementation keeps hash-level
  primitives only.
- Block size budget at full adoption: assume ~5 KB per transaction after
  Tier 1; revisit at Tier 2 (adds merkle paths) and Tier 3 (adds proofs).


## 4. Оферы (Offers) — Tier 2: обмен без биржи (v0.2 design, 2026-11-28)

> v0.2 — после ревью pq-crypto-review (5 блокеров закрыты): maker_vk
> в файле, плечо вложено в транзакцию, правило оплаты ask, честные
> раскрытия нот, экономика от реальных размеров ML-DSA-65.

### 4.1. Модель и файл офера

Офер = пред-подписанное ПЛЕЧО (что отдаю). Файл публикуется где угодно.

```
OfferFile {
  version: 1
  maker_vk: [u8; 1952]        // ключ офера — тейкер проверяет maker_sig (A-3)
  height_expiry: u64
  maker_inputs: [ { note_commit, amount, rho, r } ... ]
        // открытия нот офера: владение доказывается раскрытием
        // (валидатор пересчитывает commit(pk,amount,rho,r) == note_commit)
  maker_outputs: [ { commit, amount } ... ]   // сдача офера
  ask: { commit: hex, amount: u64 }           // что хочет взамен
  maker_sig: ML-DSA-65 over H("vice-offer-v1" ‖ maker_part)
}

maker_part = length-prefixed бинарная сериализация (как unsigned_payload
в tx.rs — прецедент репо) кортежа {version, maker_vk, height_expiry,
maker_inputs, maker_outputs, ask}. NOT sorted-JSON: байт-детерминизм без
JSON-нормализационных ловушек.
```

Владение maker-нотами: каждое раскрытие проверяется
`commit(pk, amount, rho, r) == note_commit` И `pk == maker_vk` — все
входные ноты плеча принадлежат оферу, чей ключ подписал намерение.

### 4.2. Атомарность: OfferCompletion-транзакция

```
Transaction.offer = {                        // новое поле, ВХОДИТ в txid
  maker_part: bytes                          // канонические байты плеча (A-2)
  maker_sig: ML-DSA-65
}
inputs:  maker_inputs(открытые) ++ taker_inputs   // оба плеча
outputs: maker_outputs ++ taker_outputs           // оба плеча
```

Правила валидатора (сверх обычных):
1. `H(maker_part) == H из подписи` и `maker_sig` валидна над
   `H("vice-offer-v1" ‖ maker_part)` ключом `maker_vk`;
2. раскрытия maker-входов валидны и их pk == maker_vk (владение плечом);
   per-input подписи для maker-входов ЗАМЕНЕНЫ maker_sig (тейкер не мог
   подписать за офера, офер не знал txid);
3. подписи тейкера — обычные per-input над txid ПОЛНОЙ транзакции
   (поле offer включено в txid → тейкер биндит и плечо);
4. nullifier'ы maker-входов свежи, height <= height_expiry;
5. **ОПЛАТА ASK**: существует выход с
   `commit == ask.commit && amount == ask.amount` — РАВЕНСТВО (не ≥),
   против обхода переплатой ниже ask. Это правило делает атомарность
   конструктивной: плечо без оплаты не проходит консенсус (фикс A-1).

Мемпол-пул: nullifier'ы внутри блока проверяются последовательно
(первая completion потребляет плечо, вторая с тем же плечом отклоняется)
— паттерн уже реализован для UTXO в tx.rs.

### 4.3. Отмена, reorg, front-run

Отмена = офер тратит входные ноты обычно → nullifier'ы плеча погашены →
completion отклоняется. Reorg возвращает nullifier'ы в пул — это
стандартная семантика финальности, а не уязвимость. Front-run (офер
видит чужую completion в mempool и успевает потратить ноты раньше) —
inherent-риск тейкера, ограничен height_expiry.

### 4.4. Приватность — честная граница

- Плечо офера публично с момента публикации файла: коммиты, суммы,
  открытия нот (в v0.2 раскрытия кладутся в completion), сдача офера
  навсегда связана с офером — хуже бейзлайна Tier 2, осознанно (как у Chia).
- Сумма ask публична on-chain — это консенсусное требование правила 5.
- Тейкер: nullifier'ы не связывают его с файлом ДО включения транзакции;
  после включения связка тейкер↔офер публична (offer прикреплён).
- Полное скрытие сумм = Tier 3 (zk) — в оферах не обещается.

### 4.5. Квантовая проверка (по протоколу pq-crypto-review)

| Элемент | Примитив | Шор? |
|---|---|---|
| maker_sig / taker_sig | ML-DSA-65 | нет |
| maker_part_hash / txid / txid-байндинг | BLAKE2b-256 | нет |
| note commit / nullifier / merkle-пути | BLAKE2b | нет |
| Владение нотой | раскрытие (pk, amount, rho, r) + recommit | нет |

ECC нет нигде; владение нотой = ML-DSA + открытие коммита, без ECDH —
фиксируется как правило имплементации (не «дорешать» ECC-примитивом).
Grover квадратичен по хэшам — 256-бит коммиты покрывают.

### 4.6. Размеры и экономика (реальные ML-DSA-65: sig 3309, pk 1952)

- OfferCompletion 1+1 вход / 1+1 выход: 2×(1952 vk) + taker sig 3309 +
  taker vk 1952 + maker_sig 3309 + maker_part ≈ 12–13 КБ.
- С несколькими входами: +3.3–5.3 КБ на дополнительный вход.
- Бюджет блока §5 пересчитан: обычная транзакция 1-in/1-out ≈ 5.6 КБ;
  оферы 2–4× этого. Для блоков 10+ транзакций ок.

### 4.6.1. Резерв сети (консенсусные 5% эмиссии по умолчанию; детали — docs/pow.md §7.2)

Протокол удерживает долю субсидии каждого блока (параметр `reserve_bps`,
по умолчанию 5% = 500 б.п.; после высоты активации) на
адресе РЕЗЕРВА — холодном накопленном адресе для компенсации пользователям
при откате истории атакой 51%. Это не доверенный механизм «кошелька
оператора»: доля и адрес закреплены правилом консенсуса (ровно один выход
на `reserve_address` ровно на `floor(subsidy·bps/10000)`, остаток — майнеру;
иначе блок невалиден), поэтому никто — ни майнер, ни узел — не может её
увести. Расходование резерва = подпись ключами этого адреса (обычный
ML-DSA-65, без новых примитивов); для разделения власти рекомендуется
вывести адрес из кворума чекпойнтов 2-из-3, но мультиподпись на уровне
протокола сознательно НЕ реализуется. По умолчанию механизм выключен
(высота активации недостижима) — включение только согласованным решением
операторов; адрес по умолчанию — непригодная заглушка без известного ключа.

### 4.7. Открытые вопросы (на pow-spec-review перед имплементацией)

1. Мульти-офер (одно плечо тейкера закрывает несколько оферов) — v2.
2. Частичное закрытие — v2 (усложняет атомарность правила 5).
3. Роутинг оферов: публичный реестр vs чистый P2P-обмен файлами.
4. Взаимодействие с Tier-1 (KEM-стелс): оферы поверх стелс-адресов.
5. Комиссия оферных транзакций: тейкер платит + min fee против mempool-
   спама чужими плечами.
6. Constant-time сравнение maker_part_hash/nullifier'ов и запрет
   логирования rho/r — на этап имплементации (side-channel фаза).


### 4.8. Честное ограничение приватности (ноябрь 2026, finding из живого теста)

В текущей модели данные видны в разные моменты жизни ноты.

| Что видит наблюдатель | Почему | Граница предлагаемого Tier 3 |
|---|---|---|
| Общая сумма экранирования | Видны прозрачные входы и сдача | Сумма публичного пополнения остаётся видна |
| Связь отправителя с созданием нот | Входы и новые ноты записаны в одной транзакции | Источник публичного пополнения остаётся виден |
| Конкретная потраченная нота | Открытие позволяет пересчитать её коммит | Доказательство скрывает выбранную ноту внутри пула |
| Сумма и ключ владельца при трате | Вход содержит открытие ноты | Внутренний платёж скрывает эти поля, публичный вывод показывает сумму вывода |

Что Tier 2 ОБЕСПЕЧИВАЕТ:
- Владелец ноты скрыт за коммитом (H(vk, amount, rho, r) — без opening
  нельзя определить чей vk)
- Нота для ДРУГОГО ключа: коммит = H(recipient_vk, ...) — получатель скрыт
- Nullifier предотвращает двойную трату

При создании ноты видны источник и общая сумма экранирования. При её трате
становятся видны ключ владельца, сумма конкретной ноты и связь с её созданием.
Цель Tier 3 — скрывать эти сведения для платежей внутри отдельного пула.

### 4.9. Закрытые переводы (Tier 2 + шифрованная доставка, декабрь 2026)

Рабочая операция «Закрыть перевод»: транзакция создаёт 2–5 нот на ключ
получателя (непрозрачные коммиты, публичные суммы outputs = 0), а доставки —
шифрованные конверты ML-KEM-768 + AES-256-GCM (1156 байт, формат VCP1) в
отдельном журнале ноды. Эмпирическая проверка — аудит наблюдателем со всей
цепью и журналом: `scripts/test_closed_privacy_audit.py`.

Надёжно скрыто (проверено на живой цепи):
- Личность получателя — ни в цепи, ни в журнале нет его ключа, хешей или
  адреса; журнал и цепь не имеют общего идентификатора: слоты посылок —
  случайные байты, ноте получатель соответствует пересчётом коммита из
  собственного ключа после расшифрования.
- Суммы отдельных нот — только внутри AES-GCM; коммит не обратим.
- Форма платежа — 1–3 padding-посылки, перемешанный порядок и независимые
  случайные задержки публикации 3–60 с разрывают пару «транзакция → посылки».
- Журналом нельзя пользоваться как оружием: получатель принимает ноту только
  когда её коммит реально появился в дереве нот цепи. Конверт, запечатанный
  злоумышленником на чужой ключ доставки, расшифровывается, но нотой не
  становится — в цепи его нет.

Честные остаточные каналы (без zk не устраняются):
- Сумма пополнения видна вычитанием (прозрачные входы − сдача) — граница Tier 2.
- Отправитель виден на прозрачном входе (это же доказательство права тратить).
- В момент раскрытия ноты становятся видны vk и сумма владельца; связи с
  конкретными посылками при этом не возникает (общего идентификатора нет).
- Оператор ноды видит IP и ритм обращений; утечка dk вскрывает все прошлые
  посылки получателя.


### 4.10. Tier-3 закрытый пул: консенсус с доказательствами (декабрь 2026)

Пул-транзакции (пополнение / перевод / выход, журнал v2 на 284 байта —
specs/shielded_pool/SPEC-v2.md) интегрированы в dev-консенсус ноды;
узловые правила, бюджет и окно якорей — в
specs/shielded_pool/README.md (раздел «Формат v2 и экономика»).
Против границ §4.8 и §4.9 закрыто теперь:

- Трата внутри пула не раскрывает о потраченной ноте ничего: ни vk,
  ни суммы, ни позиции в журнале нет — открытие, путь Меркла и
  сохранение суммы проверяются внутри доказательства. Строки §4.8
  «конкретная потраченная нота» и «сумма и ключ владельца при трате»
  закрыты; граница §4.9 про раскрытие vk и суммы ноты для платежей
  пула больше не действует.
- Аннулятор ключевой по nk (HMAC-BLAKE2b по spend-tag): без nk по
  аннулятору нельзя связать трату с нотой, а две траты одного
  владельца не склеиваются по общему идентификатору.
- Владелец нот пополнения скрыт за доказательством: сумма пополнения
  видна (из прозрачного баланса), получатель — нет. Плательщик
  прозрачного входа остаётся виден — та же граница, что в §4.8.
- Выход раскрывает только собственную сумму: ровно один прозрачный
  вывод `(exit_dest, exit_amount)`; закрытая нота, профинансировавшая
  вывод, не раскрывается.

По-прежнему видно в цепи: суммы пополнений и выводов, комиссии,
якоря (корни пула), аннуляторы, непрозрачные коммиты и конверты нот
(vcp1, без метаданных получателя), время блоков и порядок операций.

Честные остаточные каналы (не устраняются ни доказательством, ни
консенсусом):
- Временная корреляция редких сумм: один ввод на 17 VC и один вывод
  на 17 VC в близком окне связываются наблюдателем без вскрытия.
- Оператор ноды видит IP и ритм обращений клиента — граница §4.9.
- Латентность генератора доказательств: время рассылки закрытого
  платежа задано генерацией доказательства, а не умыслом; разброс
  выдаёт железо клиента.
- Форма расхода с одним входом: каждая трата потребляет ровно одну
  ноту, арность графа (1 аннулятор → 1–2 коммита) наблюдается
  напрямую — дробление баланса на ноты видно.
- Proof-вход формально требует подпись владельца-декларации (по
  blake2b("pool-owner" ‖ txid)). Кошелёк подписывает её ЭФЕМЕРНЫМ
  ключом: настоящая привязка к ноте — ключевой nullifier и подпись
  скрытого владельца внутри witness; случайный vk в цепи не связывается
  ни с чем. (До эфемеризации аудит Tier-3 ловил этой подписью vk
  кошелька и склейку пополнение↔траты — закрыто.)
- Внешний криптографический аудит схемы и реализации перед mainnet
  обязателен (таблица готовности specs/shielded_pool).

Сборка ноды с Cargo-фичей `zk` проверяет succinct STARK через RISC Zero 3.1.0.
Она сверяет все 284 байта журнала и проверяет доказательство для образа
`a67cfd95062644f25e5b7beeeb079c5b6a3b29a2120eb71cd9950d96855caaa6`.
В тестовом векторе перевода доказательство занимает 223 794 байта. На Windows
проверены этот вектор и отказ при подмене журнала, образа или доказательства.
Для создания нового доказательства требуется отдельный генератор. Флаг
`--dev-pool-no-verify` предназначен для тестов с синтетическими данными.
Переменная `VC_POOL_PROVER` кошелька задаёт локальный путь построителя либо
SSH-адрес `ssh://[user@]host[:port]/путь` (или `user@host:/путь`); генерация
выполняется только на Linux. Удалённый провайдер получает witness целиком
(nk, суммы, раскрытия) и может связать платёж с отправителем — SSH-транспорт
включает сам владелец кошелька и только на доверенной машине; по умолчанию
используется локальный построитель.


## 6. Финальность чекпоинтами (VC/checkpoint/1, декабрь 2026 — имплементировано)

Финальность реализуется кворумом подписей: группа заранее настроенных
ключей-подписантов (ML-DSA-65, тот же примитив, что и в транзакциях)
подписывает дайджест `BLAKE2b-256("VC/checkpoint/1" ‖ le64(height) ‖ hash32)`,
и при достижении порога (threshold) чекпоинт считается финальным — консенсус
отклоняет любую цепочку-кандидат, переписывающую закреплённый блок.
Цена такой схемы — это цена доверия: безопасность больше не опирается только
на накопленную хеш-мощь, а требует, чтобы меньше `threshold` подписантов
сговорились или скомпрометировали ключи; кворум не проверяется доказательством,
он принимается как настройка узла. Вторая цена — зависимость от
доступности: узлу нужны актуальные валидированные чекпоинты (сбор по RPC и
обмен с пирами), без них он остаётся на чистом правиле работы, а глубокие
реорганизации сверх `MAX_REORG_DEPTH = 500` блоков без пересечения с
валидированным чекпоинтом отклоняются, чтобы внезапная атака большинства
не могла далеко переписать историю до реакции операторов.
