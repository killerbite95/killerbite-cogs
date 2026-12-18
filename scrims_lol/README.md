# ScrimsLoL

> **Independent training games:** new `/scrims create` publications use the
> training workflow below. Existing Red Config scrims keep their original
> commands and recorded formats; they are not converted into individual games.

Board de scrims de League of Legends por servidor. Incluye equipos con capitán, roster de titulares y suplentes, y la board completa de scrims: posts de `equipo`, `mix` o `abierto`, apuntados, TTL, hilo privado al emparejar, cierre con marcador obligatorio y fotos opcionales por partida.

> Prefijo de ejemplo `!` (el de La Trini). Es un cog híbrido: también funciona con `/` tras `!slash enablecog ScrimsLoL` y `!slash sync`.

## Mensajes privados y post público

Los mensajes de gestión (crear equipo, ver equipos, errores, confirmaciones) son **privados**: efímeros en slash y autoborrados a los 20 segundos en prefijo. Lo único que se publica en el canal es el **post de la scrim**.

## Instalación

```
!repo add killerbite-cogs https://github.com/killerbite95/killerbite-cogs
!cog install killerbite-cogs scrims_lol
!load scrims_lol
```

**Requisitos:** `embed_links`. Sin gate de roles: cualquiera puede crear un equipo y publicar una scrim.

## Independent training workflow

1. Publish with `/scrims create` and select the side and opponent type. New
   training publications do not offer best-of formats. Players can use Join to
   choose a side and position for mix or open sides before a rival accepts.
2. The other representative accepts using the publication button. A private
   thread is created with an encounter panel. If creation fails, use
   `/scrims training thread` with the encounter ID to retry.
3. Each representative uses **Edit lineup** or `/scrims training slot` to
   choose the five players on their side. `/scrims training blue` changes which
   side is blue while the game is being prepared. Both representatives must
   confirm their lineups from the panel or `/scrims training action start`.
   Changing a lineup clears that side's confirmation.
   Public signups and registered team starters are copied into the first game's
   lineups; positions assigned from team rosters must be reviewed. Later games
   copy the preceding lineup and can be edited before confirmation.
4. A participant proposes the winning side with the panel or
   `/scrims training result`; a participant on the opposite side confirms or
   disputes it. Staff can resolve a dispute or correct a completed result with
   `/scrims training correct` and a reason. `/scrims training pending` restores
   the confirmation controls if a notification is lost.
5. To continue, one representative proposes another game and the other accepts
   or declines. Accepting prepares a new game with a copy of the previous lineup.
   Declining has no penalty. `/scrims training history` shows one game per page;
   `photo` and `stats` under the same group attach data to a specific game.
   Screenshots can be provided by HTTPS URL or attachment.

Open publications, pending proposals and inactive encounters expire separately.
Inactive encounters close while retaining any ongoing or pending game. Use
`/scrims training finish` to close an encounter voluntarily and
`/scrims training recover` to reopen one. Staff can replace a representative
after a deletion; `/scrims training thread` recovers a missing thread and
`/scrims training panel` restores controls after an interrupted Discord update.
Administrators can configure the continuation deadline with
`/scrims training timeout`.
New training data uses versioned tables in the identity SQLite database and
never updates an inhouse MMR. Legacy data remains in Red Config.
The shared match schema stores scrim and inhouse modes with independent result
events and administrator actions. Phase 2 match IDs and linked lineups, photos,
statistics and controls are migrated transactionally; legacy Red Config scrims
remain unchanged. Back up the database before loading the upgraded cog.
The expiry task attempts to remove outdated Discord controls. If Discord is
unavailable, stale controls can remain visible; the database rejects their use.

## Legacy scrims

The following describes the existing Red Config records and their commands.
Creating a publication now uses the independent workflow above.

Legacy scrims can still be joined, closed, cancelled and inspected using their original commands and buttons. Existing team management remains available. The dashboard teams page remains read-only.

## Referencia completa de comandos

Prefijo `!` como ejemplo. `<obligatorio>` · `[opcional]`.

### Scrims (los comandos info, join, leave, close, cancel y photo son para registros legacy)

| Comando | Descripción | Permiso |
|---|---|---|
| `!scrims create [lado] [busca] [cuando] [contacto]` | Publica una búsqueda de entrenamiento independiente. | Todos |
| `!scrims list` | Scrims abiertas del servidor. | Todos |
| `!scrims info <id>` | Detalle de una scrim. | Todos |
| `!scrims join <id>` | Te apuntas al lado rival (mix/abierto). | Todos |
| `!scrims leave <id>` | Sales del lado rival. | Apuntados |
| `!scrims close <id> <marcador>` | Cierra con marcador (por ejemplo `2-1`). | Participantes o staff |
| `!scrims cancel <id>` | Cancela la scrim. | Autor o staff |
| `!scrims photo <id> <partida> [enlace]` | Guarda una captura. En prefijo puedes adjuntar la imagen al comando. | Participantes o staff |
| `!scrims timezone [zona]` | Muestra o fija la zona horaria para interpretar las horas. | Admins |

### Equipos

| Comando | Descripción | Permiso |
|---|---|---|
| `!scrims team create <nombre> [etiqueta]` | Crea un equipo y te hace capitán. | Todos |
| `!scrims team info [miembro]` | Tarjeta de un equipo (el tuyo si no indicas miembro). | Todos |
| `!scrims team list` | Lista los equipos del servidor. | Todos |
| `!scrims team add <miembro> [rol]` | Añade un miembro como titular o suplente. | Capitán |
| `!scrims team remove <miembro>` | Elimina un miembro del equipo. | Capitán |
| `!scrims team leave` | Sales de tu equipo. | Miembro (no capitán) |
| `!scrims team transfer <miembro>` | Cede la capitanía a otro miembro. | Capitán |
| `!scrims team delete` | Elimina el equipo (con confirmación). | Capitán |

**Notas:** un usuario pertenece como mucho a un equipo por servidor, pero puede jugar como invitado en cualquier scrim. Un lado de equipo se guarda como equipo; un lado mix o abierto se guarda con sus apuntados.

## Player identity

Player identity is scoped to the Discord server and Discord user ID. Riot IDs are
declared by players and are not proof of account ownership. The first active
account is the primary account. `scrims identity add`, `rename`, `primary`,
`retire`, `alias`, `unalias`, and `show` manage the profile. Use `show` to find
an account ID. Quote Riot IDs containing spaces when using prefix commands.
Current Riot IDs cannot be registered to two users in the same server; contact
staff to resolve a conflict. Account names are retained when renamed or retired.
Use `/scrims identity panel` for a private panel with account selection, buttons,
and modals. The panel is available through slash commands only. Alias matches
are intentionally not unique: they are hints, not proof of identity.

Existing scrims and teams remain in Red Config. Identity data is stored in
`identities.sqlite3` in the cog's Red data directory. Database initialization
uses versioned, transactional schema migrations when the cog loads. Do not
deploy until the operator has verified a single bot instance and local persistent
storage, and has tested backup and restore on a separate copy.
Schema version 2 compares Riot IDs after Unicode normalization, case folding,
and removing whitespace around `#`. If previously stored active IDs collide,
the migration fails without committing; resolve the conflict on a backup in a
test environment before retrying. It never silently reassigns an account.
Schema version 3 reserves account IDs using a persistent SQLite sequence and
records identity changes and their actor. Deleting a user also deletes that
user's identity change records. Historical characters normalized by older
versions cannot be reconstructed; newly entered names retain their original
characters. A version 2 database cannot reveal IDs deleted before migration, so
old in-memory panels must be discarded during the required cog reload.

## Backup and restore

1. Stop the bot. Take a consistent backup of the complete Red data directory,
   including Red Config and the cog data directory. The two stores must be
   restored from the same stopped-bot backup.
2. Verify the SQLite copy with `PRAGMA integrity_check` and preserve the original
   files. The `IdentityStore.backup` method also uses SQLite's backup API and
   refuses to overwrite an existing destination; a live SQLite-only backup is
   not a coordinated backup of Red Config.
3. Test restoration in a separate, offline bot instance. Stop the instance,
   restore both stores together, verify database integrity, then start the test
   instance and inspect teams, scrims, and identity profiles.
4. For a real recovery, stop the bot, preserve the current data directory, and
   restore the verified matching backup. Do not copy only the main SQLite file
   while a bot is running; SQLite journal files may contain necessary changes.

The operator must include backups in the deletion and retention policy. Actual
Red lifecycle, dashboard, slash command registration, and production backup
integration still require verification in a Red test instance.

Run the dependency-free isolated tests from the repository root with
`python -m unittest discover -s tests -v`. Discord panel tests use stubs and do
not verify actual Discord rendering, interaction expiry, permissions, slash
registration, localization, or Red lifecycle behavior. Those checks, including
a coordinated Config/SQLite backup and restore, remain integration work.

## Inhouse queues

Administrators can use `/inhouse setup` to create a queue and publish its
controls, `/inhouse manage` to enable it or adjust the ready timeout, and
`/inhouse restore` to replace a deleted queue message. Players choose a primary
position, optional secondary and Fill; an invitation must be accepted before
two waiting players form a duo. A player can wait in only one queue per server.
Compatible teams preserve duos and prioritize older players before position
preferences and competitive ratings, starting at 1000 by default.

Ready checks default to 120 seconds. Players who confirmed return to the queue
with their original priority if a player rejects or the check expires. Queue
entries, reservations and confirmations persist across restarts. Use
`/inhouse active` to find an active reservation and `/inhouse lobby <id>` to
recover its private thread. Matches and results use the shared match store;
test-mode matches are excluded from individual history. Queue and match
creation are atomic in SQLite and prevent participation in concurrent active
inhouse games within the same server.

A player who confirmed and then rejects is not returned to the queue. When a
duo partner does not return, the remaining player waits for that partner; the
queue panel or `/inhouse duo_disband` lets them continue alone. Closing a queue
with `/inhouse manage` cancels pending ready checks by default; set
`cancel_pending` to false to close registration while allowing those checks
to finish. A duplicate ready message cannot replace the bound message. A crash
between sending a message and recording its ID can still leave an unbound
Discord message that may require manual removal.

Competitive queues create a rating snapshot for each new non-test match. Games
created before activation have no snapshot and are never rated retroactively.
`/inhouse rating_scope` selects the server-wide scope (0) or a queue's own
scope for future matches. `/inhouse rating_config` creates a new immutable rules
version; new reservations retain their captured rules and scope through the
ready check. Reservations created before this migration lack a saved snapshot
and use the current configuration when they start; their prior settings cannot
be reconstructed.
Defaults are 1000 initial MMR, K32, K64 for the first 10 games, and scale 400.
The matchmaking search prioritizes queue age when selecting players and then
balances their roles and ratings while preserving accepted duos. Each step away
from a preferred role costs the equivalent of a 200-MMR team-average gap, so
small rating differences do not displace a preferred position. It rechecks the
rating revision before reserving players.

Confirmation, correction and cancellation replay the affected chronological
suffix in the same SQLite transaction as the result. Per-player checkpoints
provide the preceding state; migration backfills existing movements. The
`RatingStore.repair_scope` method rebuilds the complete scope, and `verify_scope`
compares a consistent temporary copy against a complete rebuild.
Scrims, test games and void games never affect ratings. Rebuilds retain later
games and lineups; changed movements are retained as versioned audit records.
Deleting a player removes the Discord-to-rating mapping and rotates the internal
token used for replay; the remaining token is pseudonymous historical data, not
a guarantee that an individual could never be inferred from match context.
Rating movements and calculations use Python binary floats,
rounded to six decimal places after each game; displays round to whole MMR and
one decimal for a change. `/inhouse profile`, `/inhouse ranking` and
`/inhouse ranking_post` display competitive data. Persistent boards use buttons
to change pages and can be recreated if their Discord message is deleted.

Different K factors do not conserve the sum of all ratings: with equal teams,
five established winners against five provisional losers change the total by
-80, with the opposite result changing it by +80. Run
`python tests/simulate_ratings.py` for the deterministic mixed-player
simulation. These values are reference parameters and should be evaluated on
the community's actual match patterns before changing the policy. Early-game
corrections can still replay a long suffix while holding the SQLite write lock;
performance at production scale remains to be measured. Run
`python tests/benchmark_rating_replay.py --verify 1000 10000` to measure a
last-game correction and compare movements, profiles and checkpoints against a
complete replay using synthetic temporary data. Only messages with changed
movements are marked for refresh; failed updates are retried. A Discord message
the bot cannot edit may still expose older content and requires manual action.

The queue schema is migrated transactionally at load. Existing scrims and Red
Config records remain in their current stores. Discord and SQLite do not share
a transaction: a process crash immediately after creating a Discord thread but
before recording its ID can leave an orphan thread. Check and remove such a
thread manually. Validate private-thread creation, access, recovery, command
registration, translations and actual restart behavior on an isolated Red
instance before any deployment; these cannot be confirmed by isolated tests.

## Dashboard and moderation

The existing Dashboard integration exposes server-scoped activity, queues,
rating rules and scopes, rankings, profiles, matches, training encounters,
identity operations, suspensions, audit records and recovery controls. Queue
and rating configuration require server management permissions; moderators may
resolve results, inspect identities and manage suspensions without gaining
access to those settings. POST actions use the Dashboard-provided form and
CSRF validation. Actual form rendering, permission behavior and Discord access
must still be verified with the installed Dashboard and Red in an isolated bot.
Dashboard localization and actual translated rendering must be verified in the
isolated Red instance.

Temporary suspensions are enforced for inhouse queue entry and new training
participation; suspending a player cancels their pending ready check while
preserving confirmed teammates' priority. The suspension action and expiration
remain in the server-scoped audit history. Moderators and bot administrators
must still follow the server role hierarchy when targeting a member.
Historical teams remain in Red Config. Administrators can create and delete
teams and manage rosters from the Dashboard using the shared team operations.

User deletion removes direct links and rotates rating replay tokens. Discord
control messages are edited on a best-effort basis, including queue, ready,
lobby and recorded result messages. A missing permission, inaccessible thread,
untracked message, attachment or third-party copy cannot be erased by that
operation automatically and must not be treated as successfully removed.

## ArenCup Draft (integration pending real-world verification)

ArenCup is disabled by default. The bot owner supplies its single shared token
privately through Red's `[p]set api arencup_draft api_key,<key>` command and
authorizes each server's organization with `/arencup authorize`. A scope probe
verifies token access; the owner's authorization establishes the trusted mapping
between the Discord server and that organization. Server administrators then
configure the draft template and independently enable scrims, Inhouses and
individual queues. Dashboard settings never accept an organization ID or key.

Confirmed lineups are captured for a separate BO1 draft per game. Background
recovery retries creation and polls the API independently of local gameplay.
Captain links are delivered individually by DM; for Inhouses the TOP player is
designated as draft captain. `/arencup link` privately recovers role links,
with manager and stream access limited to moderators. The spectator link is
published in the configured channel. Confirmed local results remain authoritative;
remote drafts never alter local results or ratings. Because the external API has
no conditional result update, a correction during an in-flight request can leave
the external result temporarily stale until the next successful reconciliation.

Local deletion redacts queued snapshots and observations. It cannot remove
already-sent personal information from ArenCup or retract links delivered to
Discord; those external copies require separate handling. HTTP requests, Red's
token management, Discord delivery, permission behavior and the Dashboard must
still be tested together in an isolated real bot before enabling this feature.

## NaN screenshot recognition

Recognition is independent of ArenCup and disabled by default. The bot owner
sets the global token privately using Red's `[p]set api nan api_key,<key>`.
Only the owner can set the expiring global policy with `/nan policy` or the
owner-only Dashboard page. The owner chooses three model IDs, an expiration,
global daily limits for primary and paid fallback requests, and must explicitly
authorize potentially billable requests. Alternative models require a separate
owner opt-in; `deepseek-v4-flash` is reserved for fallback. The policy records
request reservations, not a monetary cap: the owner must account for provider
prices and subscription changes. `/nan usage` reports reservations and tokens
reported by saved responses; it is not a billing statement.

No per-key hard credit budget or preflight maximum charge for image inference is
documented in NaN's public API as of 2026-12-18. The account credit pool is not
a budget for this cog: other clients may spend it concurrently, packs can be
used after plan credits, and automatic recharge may be enabled. Prices and
subscription coverage can change. Request limits and the completion-token cap
are neither a credit ceiling nor a reliable advance price quote. Potentially
billable inference remains disabled unless the bot owner explicitly authorizes
it; doing so accepts that no monetary ceiling is guaranteed. If a hard spending
cap is required, do not enable billing until the provider offers and verifies
one. An owner-defined estimate would not enforce a cap.

Each inference attempt is recorded before dispatch in SQLite; concurrent calls
retain separate entries. Token usage returned by a response is recorded even if
the overall job subsequently fails. A timeout, cancellation, process crash or
response without usage leaves the call's consumption unknown, never zero, and
prevents automatic retry of that job. A manual retry can create another charge.
The private owner-only `/nan usage` also queries and records NaN's read-only
`GET /v1/usage` account snapshot when available. It includes activity outside
the cog, can lag in-flight calls and is not a reservation or spending cap.
Neither local logs nor this aggregate can establish a timed-out call's charge.

Server administrators enable scrims and/or Inhouses through `/nan settings`
or the Dashboard and explicitly enable individual Inhouse queues through
`/nan queue`. Test games never submit images. An attachment posted by a
participant in the match thread, or submitted with `/nan upload` there, is
validated, deduplicated and queued. Up to ten distinct images per match are
accepted. Use `/nan status` and `/nan review` with the returned job ID.

The three models are called independently in parallel after the provider's
model catalog confirms vision and structured-output capabilities. Consensus is
per field and identity; conflicting duplicate slots are discarded. Unknown
identities are not assigned automatically. Draft lineups and champion picks can
help match players when available. The private review panel links to the
player's identity controls for name changes and alternative accounts. Identified
statistics may be saved without overwriting existing values; complementary
screenshots can fill missing fields. A recognized winner is proposed through the
shared result engine and still needs the opposing team's confirmation. Optional
automatic proposal is off by default. A newer manual result or correction cannot
be overwritten by a late recognition.

The paid fallback is attempted only when primary errors leave no usable data,
after its request is reserved against the owner-set request limit. Valid but
conflicting primary responses never trigger it; disagreements require human
review and disable automatic result proposals. Fallback winners, duration and
player statistics are displayed as unconfirmed suggestions and never assigned
automatically. Permanent authentication, quota or policy errors do not trigger
paid fallback. An uncertain paid call
is not automatically repeated after a restart. Manual result reporting remains
available if recognition fails. `/nan retry` and the Dashboard retry failed
jobs without repeating an already reserved paid fallback.

Screenshot bytes are retained in SQLite while jobs are pending or failed and
removed after processing; associated Discord attachment links are stored in the
shared match history. User deletion redacts affected jobs and removes their
recognition-created photo references, but cannot erase external copies or old
backups automatically. Red, Discord, Dashboard and NaN integration must still be
tested with an isolated real bot before enabling this feature.

For reproducible offline evaluation, run `python scrims_lol/evaluate_nan.py
manifest.json`. Each case supplies an image path relative to the manifest,
its SHA-256, saved model observations and expected annotated fields. The tool
never calls NaN; it reports correct, incorrect, unresolved and unexpected
fields. Save real model responses separately under the owner's usage policy.
For example, after replacing the hash and annotations with real values:

```json
{
  "cases": [{
    "id": "scoreboard-01",
    "image": "images/scoreboard-01.png",
    "sha256": "replace-with-sha256",
    "observations": {
      "qwen4-35b-a3b": {"winner": "blue", "players": []},
      "gemma4": {"winner": "blue", "players": []},
      "qwen3.6": {"winner": null, "players": []}
    },
    "expected": {"winner": "blue", "duration_seconds": null, "players": []}
  }]
}
```
