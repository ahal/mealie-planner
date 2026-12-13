# Mealie Planner

A configurable meal-planning container. Mealie owns your recipes, calendar, and shopping lists.
The model proposes recipes; Python validates dates, exclusions, history, quantities, and writes.

## Run locally

Python 3.12+ is required. Install with `uv sync --extra dev`, copy `config.example.yaml` to
`config.local.yaml`, and configure your Mealie URL, API credentials, model, and household.
Set `runtime.state_dir` to a writable local directory. The model must support the OpenAI Responses
API, strict structured outputs, and `web_search` when new recipes are enabled.

```sh
uv run mealie-planner --config config.local.yaml validate-config
uv run mealie-planner --config config.local.yaml preview
uv run mealie-planner --config config.local.yaml run
uv run mealie-planner --config config.local.yaml status
uv run mealie-planner --config config.local.yaml schedule
```

`preview` reads Mealie, calls the model and fetches public source pages, but never writes to
Mealie or imports recipes. It can incur API charges. Local lock/database files may be created.
`--reference-date YYYY-MM-DD` on preview/run sets the scheduling occurrence date; it is not the
target week's start. No command deletes or overwrites existing calendar entries.

## Configuration

Every household requirement and both schedules are configured in YAML. Unknown fields fail
validation. Examples are synthetic; keep your real configuration in your deployment repository.

- `schedule.cron`: five-field cron, interpreted in `schedule.timezone` (IANA).
- `schedule.catch_up`: when enabled, execute only the latest missed occurrence within
  `catch_up_max_hours`. The first scheduler startup has no missed history to replay.
- `planning.week_starts_on` and `week_offset`: choose the calendar week relative to the occurrence.
  A Sunday run with Monday week start and offset 1 plans the immediately following Monday.
- `planning.meals`: any combination of Mealie meal types; each has weekdays, servings, a preferred
  cooking time (`max_total_minutes`, a soft target), and optional weekday overrides. Existing range/week entries also occupy their covered slots.
  Weekdays accept lowercase full names or three-letter abbreviations (`mon`, `tue`, `wed`, `thu`,
  `fri`, `sat`, `sun`) in `days`, `week_starts_on`, and override keys. Forms can be mixed;
  duplicate weekdays, including aliases such as `wed` and `wednesday`, are rejected.
- `requirements`: exclusions, ingredient aliases, ambiguous compounds, banned recipe IDs,
  preferences, dislikes, cuisines, history sources/lookback, and desired new recipe count.
- `model`: endpoint, model identifier, credential reference, request and token limits.
- `runtime`: state directory, read retry count, timeouts, candidate/source limits, and log level.
- `shopping`: enable/disable, weekly or shared list, and list name. Pantry subtraction is manual;
  setting `subtract_pantry: true` is rejected rather than silently ignored.

The planner reads a single recipe Extra named `meal_planner_role`, with values `complete`, `main`,
or `side`. Set or edit this value in Mealie's recipe Extras to override classification. Existing
values are authoritative: Python uses them and the model cannot replace them. For recipes without
this metadata, the model classifies the actual ingredients and instructions; if it leaves the role
unclassified, the recipe keeps the previous standalone behavior. A real run saves missing roles for
selected recipes, including newly imported sides, without changing unrelated extras. Preview never
saves metadata. Clear the value to allow classification again. Invalid nonempty values are rejected.
The planner still reviews ingredients on every run; only the role decision is reused.

Complete meals stand alone; other mains get one or two complementary side recipes. Each component is a separate
Mealie calendar entry in the same meal slot, scaled to the configured servings and included in
shopping quantities. Sides obey the same ingredient and history checks as mains. Cooking times
are added together against the preferred slot time, conservatively allowing no parallel cooking.
Longer meals remain eligible: filling the week takes priority over meeting the time target. The desired
new recipe count applies to mains; new sides can be discovered and imported separately. If discovery
exhausts its URL attempts without enough usable new recipes, saved recipes fill the remaining slots
where possible and the planner logs a warning. Simple sides may repeat within the planned week. Existing calendar meals are preserved, so this applies
to newly planned meals rather than retrofitting meals already on the calendar.

Hard requirements are never relaxed. Preferences rank otherwise eligible recipes. If saved
recipes are insufficient, the planner discovers additional new recipes. A failed or incomplete
proposal leaves the calendar unchanged; imports may remain if a later import fails.

The shellfish exclusion expands to common crustaceans, molluscs, and derivative ingredient names.
Add household-specific aliases and ambiguous compounds in configuration. Ingredient/instruction
keyword rejection is followed by model review of the full ingredient list. Missing or ambiguous
content is rejected. This is conservative filtering, not an allergen certification: source
recipes and models cannot establish product cross-contact or undisclosed product ingredients.
Continue checking actual products when cooking.

Only published recipes with complete structured Recipe data, clear serving counts, explicit
total time (or published prep/cook durations) and a photo are eligible for discovery. Sources without
that data are skipped. ISO durations with day components, explicit serving labels, and duplicate
copies of identical Recipe JSON-LD are supported. Failed URLs and parsing/HTTP errors are logged.
New recipes use URL import with structured-data fallback, photo upload fallback, and readback
verification of source, content, timings and servings. Shopping lists scale leading ingredient
quantities, including fractions and ranges, even when imported ingredients remain text. Matching
text ingredients and common unit spellings are combined; different units and preparation notes
stay separate. Ingredients without quantities (such as salt to taste) have no dummy quantity.
Ambiguous numeric text keeps a short quantity-review note when scaling is needed.

## Recovery and manual edits

SQLite under `runtime.state_dir` persists the proposal, run status, write intents, and grocery
contributions. Back up this directory. Never share it between different Mealie households.
One process runs at a time using a filesystem lock.

Remote writes have persisted intents and readback. If a timeout may have committed, the planner
looks for the resulting entry rather than issuing another POST. If no result can be established,
the intent remains pending and the run fails visibly. Inspect `status` and Mealie before resolving
an uncertain write; do not erase state and rerun blindly. Non-ambiguous read errors use bounded
retries; model calls and mutations are never blindly retried.

Rerun `run` with the original reference date to resume. Existing manual slots are preserved.
Previously acknowledged items removed by a person are not recreated. An edited calendar slot
is preserved even when it was originally generated. The initial grocery contributions are frozen:
changing a meal manually does not reconcile its groceries. Adjust those manually in v1.

The scheduler persists its cursor and occurrence claims. It skips nonexistent spring-forward
times and deduplicates repeated autumn local minutes. A scheduled failure is recorded, not
retried every polling interval; resume explicitly with `run`. Configuration reloads each poll;
in-flight work uses the validated configuration it started with. Changing `state_dir` requires
a container restart. Different cron/timezone settings establish a new schedule identity.

## Container and deployment

```sh
mkdir -p data
# Ensure data is writable by container UID 1000 (or configure a matching container user).
docker compose build
docker compose run --rm planner --config /config/planner.yaml preview
docker compose up -d
```

Set `MEALIE_API_TOKEN` and `OPENAI_API_KEY` outside version control, or use each API's
`token_file` setting with read-only Docker secret mounts. Only the configured Mealie server
receives its token. Public recipe fetches use a separate unauthenticated client.

The container exposes no port and runs as an unprivileged user with a read-only root filesystem.
Mount configuration read-only and persist `/data`. Logs go to stdout/stderr with Compose rotation.
`max_calls`, `max_output_tokens`, and runtime limits bound work, not an exact dollar amount.
Use provider billing controls as well. Selected recipe content and household preferences are
sent to the model provider. Preview/run/status produce JSON for inspection.

Tagging `v0.1.2` publishes `ghcr.io/<owner>/<repository>:0.1.2` through the included workflow.
Keep the image version, household YAML, volume mappings and secret references in your infrastructure
repository. Publishing images and deploying the stack are separate from local implementation.

## Development

```sh
uv sync --extra dev
uv run ruff check .
uv run pytest -q
docker build -t mealie-planner:test .
```

Tests use synthetic recipes and mocked HTTP, never a production Mealie server or real model.
An opt-in real-server test is available with `LIVE_MEALIE_URL=http://127.0.0.1:<port>
uv run pytest tests/test_live_mealie.py`. It requires a fresh disposable Mealie instance,
uses its default administrator, creates synthetic data, and refuses non-loopback destinations.
The integration targets Mealie v3.32's REST schema. Before scheduling against your household,
review a preview and verify a run and interrupted-run recovery against a disposable household.
