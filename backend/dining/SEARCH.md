# Dining search API

`GET /dining/menus/search/` (also available under `/api/dining/menus/search/`).
This endpoint provides a working baseline for the more advanced backend search.
The existing `/dining/menus/` and `/dining/menus/<date>/` endpoints keep their
behavior and caching. Send search parameters to the new endpoint only.

## Query parameters

| Parameter | Meaning |
| --- | --- |
| `q` | Optional case-insensitive substring of the item name, at most 255 characters. Leading/trailing whitespace is removed; blank means no name filter. |
| `serving_time` | Optional ISO 8601 timestamp, e.g. `2026-09-20T12:12:00-04:00`. Returns meals with `start_time <= serving_time < end_time`. Defaults to now when neither time nor date is supplied. Prefer an explicit offset or `Z`; an omitted offset uses America/New_York. URL-encode a positive offset's `+` as `%2B`. |
| `date` | Optional `YYYY-MM-DD`, mutually exclusive with `serving_time`. Today returns only meals serving now in America/New_York. Other dates return all stored meals for that date, including future meals. Dates with no loaded menus return `[]`. |
| Dietary tags | Optional booleans using DRF's standard parsing; clients should send `true` or `false`. Omitted tags impose no restriction. Every supplied tag must match the **same item**. |

Supported tags:

```text
vegetarian vegan in_balance halal kosher jain farm_to_fork locally_crafted
garden_grown seafood_watch organic humane raw_undercooked peanut tree_nut
sesame shellfish fish soy milk egg ask_us wheat_gluten
```

`halal=true` requires the halal tag. `peanut=false` excludes items tagged with
peanut; `peanut=true` requires that tag. The loader stores missing tags as false,
so false means “not tagged,” not a verified allergen-free claim. Items tagged
`ask_us=true` remain eligible unless explicitly excluded with `ask_us=false`.
Condiments are treated like any other item when included in a loaded station.

## Requests and responses

```http
GET /dining/menus/search/?q=chicken&peanut=false
GET /dining/menus/search/?vegan=true&ask_us=false
GET /dining/menus/search/?date=2026-09-21&halal=true
GET /dining/menus/search/?serving_time=2026-09-20T12:12:00-04:00&q=chicken
```

The response is a JSON array using the existing `DiningMenuSerializer` shape.
Only matching items and nonempty stations/menus are returned. Example (item
fields abbreviated here; the API includes every existing item field):

```json
[
  {
    "id": 4201,
    "venue": {
      "venue_id": 101,
      "name": "Example Dining Hall",
      "image_url": "https://example.com/dining-hall.jpg"
    },
    "date": "2026-09-20",
    "start_time": "2026-09-20T11:00:00-04:00",
    "end_time": "2026-09-20T14:00:00-04:00",
    "service": "Lunch",
    "stations": [
      {
        "name": "Grill",
        "items": [
          {"item_id": 8101, "name": "Chicken", "peanut": false, "ask_us": false},
          {"item_id": 8102, "name": "Lemon Chicken", "peanut": false, "ask_us": true}
        ]
      }
    ]
  }
]
```

Use the date to load the full menu with `/dining/menus/2026-09-20/`, then use the
menu ID, venue, service, station name and item ID to navigate within it. Station
names follow the existing API; there is no new station identifier. Menu IDs can
change when menus are reloaded, so clients should also retain the meal metadata.

Exact name matches precede partial matches **within each station**; ties sort by
case-insensitive name and item ID. Menus sort by date, start time, venue ID and
menu ID; stations sort by ID. Grouping is preserved rather than globally ranking
items across menus. Multiple words are matched as one substring. Descriptions,
ingredients, typo correction and semantic similarity are not searched yet.

No matches: `200 OK` with `[]`.

Invalid values return `400 Bad Request` with field-keyed lists of messages.
Unknown parameters are ignored; repeated parameters use the last value.
Supplying both date and serving time returns:

```json
{"serving_time": ["Use either date or serving_time, not both."]}
```

## Extending backend search

- `DiningSearchSerializer` parses and validates the query parameters.
- `search_menus()` selects the time window and latest loaded meals, applies all
  dietary filters, and prefetches matching stations/items in at most three queries.
- `search_items(queryset, query)` is the replacement point for a future typo or
  SBERT matcher. It receives a dietary-filtered queryset and must return an ordered
  `DiningItem` queryset restricted to that scope. For an external vector index,
  intersect candidate IDs with this queryset and annotate relevance for ordering.
  Embedding storage and generation are implemented below; connecting vectors to
  search ranking remains future work.
- The existing serializers retain the mobile response contract. Search never
  reads or writes either legacy cache, and responses use `Cache-Control: no-store`.
  Any future search cache must account for every parameter, menu reloads and time
  boundaries.

Only items linked to loaded stations can be returned; the API does not fetch
additional menus or dietary information during a search.

Run the dining regression suite with `python manage.py test tests.dining`.

## Shared item embeddings

`DiningEmbedding` is stored in `dining_diningembedding`. Each `DiningItem` has a
nullable `embedding_id` foreign key. Many items can share one embedding, but each
item points to at most one current embedding. The foreign key and vector are not
included in the mobile response.

The generator combines **name, description and ingredients**, with field labels.
It removes HTML tags, decodes HTML entities, normalizes Unicode, whitespace and
case, then hashes that text. Identical text generated with the same model and
revision shares a row. Similar names or similar vectors alone do not cause sharing.
Dietary flags are not embedded and remain independent filters on each item.

The initial model is `sentence-transformers/all-MiniLM-L6-v2`, pinned to revision
`1110a243fdf4706b3f48f1d95db1a4f5529b4d41`. It produces normalized 384-dimensional
vectors on CPU. Its input limit is 256 word pieces, so long descriptions and
ingredient lists may be truncated by the model. The full normalized source text
is retained in the database. See the [model card](https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2).
Changing vector dimensions requires a schema migration; changing the model or
revision creates new rows and requires matching query embeddings in future search.

In WSL, from the backend directory, with Docker/PostgreSQL running:

```bash
export DATABASE_URL='postgresql://pennmobile:localdev@127.0.0.1:5433/pennmobile'
pipenv sync
pipenv run python manage.py migrate
pipenv run python manage.py generate_dining_embeddings
```

The migration enables pgvector in each database before creating the vector table.
The generation command requires PostgreSQL and considers only items linked to menus
dated today through six days ahead, using America/New_York time. This matches the
seven-day menu loader. Items on multiple menus are processed once; items with no
menu in that window are skipped. Run
`load_venues` and `load_next_menu` first if the database has no dining data. The
first generation downloads the model from Hugging Face; subsequent runs use the
local model cache. `--batch-size 16` lowers the number of texts encoded together
(default 32). The model loads only when new embeddings are needed.

Rerunning reuses existing embeddings, fills missing links, and repairs links after
item text edits within that window. Existing links and embeddings for items outside
the window are retained. During a menu refresh, unchanged normalized text preserves its
link; changed text clears it. Run generation after a refresh to fill those links.
Generation does not run automatically in menu-loading commands or web requests.
If an item changes during generation, its old snapshot is not attached; rerunning
processes the updated text. SBERT handles batching inside one encoding call;
all new vectors are held in memory and saved after that call completes. This
keeps the flow simple for the current dining dataset. If encoding fails, rerun
the command; embeddings saved by earlier runs can still be reused.
Old embedding rows are retained for reuse rather than automatically deleted.

Inspect the result in DataGrip:

```sql
SELECT COUNT(*) FROM dining_diningembedding;

SELECT item_id, name, embedding_id
FROM dining_diningitem
ORDER BY item_id;

SELECT embedding_id, COUNT(*) AS item_count
FROM dining_diningitem
WHERE embedding_id IS NOT NULL
GROUP BY embedding_id
HAVING COUNT(*) > 1;
```

Regression tests mock the encoder to keep ordinary test runs fast and independent
of model downloads. Run them against PostgreSQL to also exercise pgvector and the
extension migration: `pipenv run python manage.py test tests.dining`.
