# Personal journey planner · 0.4.0-alpha.1

Back up HA, install the prerelease via HACS and restart. Keep existing entries. In **Configure**, select the boarding policy and one common buffer. Set a station time in the station menu by clearing the default checkbox. Check it again to reset. Both directions use the same station IDs. Use **Developer tools → Template** with [the generator](examples/journeys.jinja) to produce actions for all profiles. Run one block at a time. To roll back, reinstall v0.3.0-alpha.1 and restart. Restore the backup if necessary.

## Практична перевірка

1. Перед оновленням збережіть резервну копію HA, список entity_id, обидві діагностики й останні ID подій для кожного профілю. У HACS виберіть іншу версію, увімкніть показ попередніх випусків, виберіть `v0.4.0-alpha.1` і перезапустіть HA. Для ручного встановлення замініть каталог компонента повністю. Збережіть обидва записи інтеграції.
2. У **Налаштування → Пристрої та служби → Укрзалізниця → Налаштувати → Змінити параметри** виберіть `reachable_first`, задайте один загальний запас. У меню **Час до станцій** виберіть ID, зніміть **Використати загальний час**, введіть хвилини й збережіть. Повторіть для потрібних станцій. Позначте прапорець для скидання. Нуль є окремим значенням. До першого завантаження назва може відображатися як ID.
3. У **Інструменти розробника → Шаблон** вставте [Jinja](examples/journeys.jinja). Скопіюйте один отриманий блок без роздільників у **Дії → YAML**. Для профілю без зворотного напрямку пропустіть reverse. Якщо оперативний моніторинг вимкнено, пропустіть його діагностику.
4. Одразу й через 24 години порівняйте для обох профілів `days`, `anchors`, `deferred_tasks`, `shared`, `next_cycle`, оперативну діагностику та журнали `get_schedule_changes`, `get_operational_changes`. Запишіть час перезапусків, випадки partial/stale, повтори instance_id, зниклі чи нові entity_id. Зміна часу сама по собі не повинна спричиняти HTTP-запитів або подій розкладу. Фонова синхронізація може збігтися з редагуванням.
5. Збережіть три відповіді для однієї хвилини й фото табло до та після leave_at. На межі вихід ще можливий. Потім має вибиратися наступна досяжна посадка того ж рейсу. Якщо жодної немає, табло зберігає плановий рядок, який картка може приховати. Перевірте перехід через північ і пробне скидання одного значення.
6. Для відкату встановіть `v0.3.0-alpha.1` тим самим способом, перезапустіть HA, звірте профілі й журнали. Попередня версія не враховує індивідуальний час. За потреби відновіть резервну копію. Видалення запису інтеграції видаляє його сховище.

## YAML

Замініть PROFILE_ID або використайте генератор. Нижче приклад зворотного напрямку до Ірпеня. ID у перевизначенні мають бути станціями посадки цього напрямку. Для прямого напрямку до Києва можна використати `station_walk_minutes: {"88": 17}`.

### Планове відправлення

```yaml
action: ukrzaliznytsia.get_departures
data:
  profile_id: "PROFILE_ID"
  direction: reverse
  mode: next_scheduled
  include_boarding_options: true
```

### Доступне відправлення

```yaml
action: ukrzaliznytsia.find_journeys
data:
  profile_id: "PROFILE_ID"
  direction: reverse
  mode: next_reachable
  include_boarding_options: true
```

### Найраніше доступне прибуття

```yaml
action: ukrzaliznytsia.find_journeys
data:
  profile_id: "PROFILE_ID"
  direction: reverse
  mode: earliest_arrival
  include_boarding_options: true
```

### Пари за сьогодні, до 50 рейсів

```yaml
action: ukrzaliznytsia.get_departures
data:
  profile_id: "PROFILE_ID"
  direction: reverse
  limit: 50
  include_boarding_options: true
```

### Тимчасовий час до станцій

```yaml
action: ukrzaliznytsia.find_journeys
data:
  profile_id: "PROFILE_ID"
  direction: reverse
  mode: next_reachable
  include_boarding_options: true
  station_walk_minutes:
    "85": 5
    "1": 23
    "2": 18
```

У виклику пріоритет має час до конкретної станції, потім загальний `walk_minutes` виклику, далі час станції у профілі й загальний час профілю. Вкажіть значення дії в цілих хвилинах 0..180. Запас додається один раз. Значення дії не зберігаються.

Явна `date` обмежує дату посадки. Без дати `earliest_arrival` порівнює всі доступні дні за актуальним ETA або планом, за рівності перемагає раніша посадка. Для старого `sort: arrival` зберігається перший день зі збігами. `search_scope: horizon` або `first_day` змінює межі find_journeys. Не поєднуйте horizon з date. Для абсолютного дедлайну використовуйте `arrive_by_datetime` зі зміщенням. За partial результат найкращий серед відомих рейсів. Перевіряйте `search_status`, `searched_through` і `truncated`.

## Boarding options v1 for card authors

One row per physical `instance_id`. Train numbers may repeat. Match selections by `selected_boarding_sequence` and `selected_arrival_sequence` within the instance. Repeated calls at the same station have distinct sequences. All timestamps use ISO 8601 with offset.

| Field | Meaning |
| --- | --- |
| `boarding_options_version: 1`, `boarding_options[]` | Alternative boarding calls. Request with `include_boarding_options: true` in either action. A simple unconfigured single-origin board may omit these fields. |
| `station_id`, `station`, `sequence`, `planned_departure` | Identity and scheduled departure at this call. Reserve `expected_departure` for verified departure data. Currently omitted. |
| `walk_minutes`, `buffer_minutes`, `walking_time`, `leave_at` | Total walking_time includes the buffer. Subtract the total once from planned departure. |
| `reachable`, `available`, `reason` | Reachable through leave_at inclusive. Availability also accounts for cancellation and deadlines. Reasons are null, departed, insufficient_time, cancelled or no_arrival_before_deadline. |
| `arrival_options[]` | Only downstream drop-offs for this boarding. Each has station_id, station, sequence, arrival_time and optional meets_deadline, expected_arrival, delay_minutes, operational_status and operational_expires_at. Ignore expired forecasts. |
| `options_truncated` | Board limited to eight trains and 32 nested pairs per train, preserving the selection. Actions return all pairs per returned instance within the window. Check action limit separately. |

For a future card, switch boarding by sequence and replace the entire displayed set of arrivals. Retain the train if any boarding remains available. Show each live arrival and its delay beside the corresponding planned arrival. Never use arrival delay to shift departure or extend leave_at. Cancelled trains remain on scheduled boards but are excluded from reachable searches.

With [M3 Cards 2.18.0](https://github.com/j0sp0r/m3-cards/releases/tag/v2.18.0), use `reachable_first`, leave card walking_time unset and set `hide_unreachable: true`. Primary stop, boarding_station, planned_departure, walking_time and arrival_options describe one boarding. Use `show_hero: false` for station and ETA notes in the list. A custom card name can replace the hero station. Native alternative selection and per-arrival delay rendering require future card support. The board refreshes locally and excludes departures from Recorder. No new polling or entities.

## Validation scope

Isolated HA Core with synthetic responses and shared client, plus 14 deterministic 12-hour replays matching 0.3.0-alpha.1. The mixed replay used 190 requests and completed at minute 120. The large-only case used 154 requests and completed at minute 60. These are fixture measurements, not live service guarantees.
