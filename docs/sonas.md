# Sonas client: protocol and data model

Reverse-engineered reference for `crude-sonas`. Source: `app.sonas.events`,
Sonas wedding-venue software by Lytesoft, app v4.58.6, Meteor 2.16. Snapshot
date: 2026-06-11.

This document is the single source for the Sonas integration: the wire protocol
and endpoint shapes, the resource map, and the data model. The `crude_sonas`
package implements the §8 CLI surface on top of it; anything Sonas offers beyond
that surface can be built from this document alone.

Epistemic markers used below: **[live]** = exercised against the real account and
confirmed; **[bundle]** = arg keys read from the minified client code, never run;
**[chunk]** = payload schema decoded statically from the dynamic-import chunk's
validators (§6.4), never run; **[app 4.66.3]** = read on 2026-12-31 in the code the
web app of that version serves to every visitor. That shows what the web app sends
and what it is defined to accept, not what the server answered.

---

## 1. Status

Built and live-verified **[live]**:

- DDP transport (TLS websocket), connect handshake.
- Login (customised Meteor accounts-password with a device fingerprint),
  device-verification handling, and resume-token caching.
- Tenant selection.
- The full §8 CLI surface: the event lifecycle, `guest`, `timeline`, `note`,
  the finance reads (`transaction list`, `invoice list/get`), `service-booking`,
  the `message`/`document`/`terms` reads, `activity`, T2 scheduling
  (`appointment` lifecycle; `availability` and `tasting` reads), and the T3
  catalog reads. Every [live]-marked write verb was trialed per the §11 policy
  on a throwaway enquiry. That was on v4.58.6, in June 2026. Sonas has since come
  to refuse writes from a client that names no version (§2) and to deliver no
  catalog records to crude's requests (§6.4); what crude does about either has
  not been run with a login (§11).

Shipped uncalled (**[chunk]**: payload shapes decoded statically, never
invoked): the finance, mail, terms, availability-write, tasting-booking, and
`service-booking confirm` verbs. The §11 list names each with the reason it was
not trialed and the way to verify it.

Out of scope (§8): reviews, platform-contracts, workflows, forms, `document add`.

---

## 2. Architecture / transport

- **Platform**: Meteor 2.16 single-page app; all data rides **DDP** (Distributed
  Data Protocol, Meteor's publish/subscribe-and-method protocol over a websocket),
  not HTTP.
  There is no public REST API (the vendor confirmed this; `api.sonas.events` is an
  AWS API-Gateway sidecar used only for `/file-upload` and `/image-upload`, plus
  the device-verification redirect in §3).
- **Endpoint**: `wss://app.sonas.events/websocket` (Meteor's raw-DDP websocket;
  not SockJS-framed). Cloudflare fronts it; a normal `User-Agent` and `Origin:
  https://app.sonas.events` on the handshake pass.
- **Framing**: plain DDP JSON messages, one per websocket text frame.
- **Connect handshake**: send `{"msg":"connect","version":"1","support":["1","pre2","pre1"]}`;
  server replies `{"msg":"connected","session":"..."}`.
- **Heartbeats**: server sends `{"msg":"ping","id":...}`; reply `{"msg":"pong","id":...}`.
- **Client version**: right after `connected`, before login, the web app calls the
  method `setClientVersion`, which needs no login, with `[{"version": "<v>"}]`, and
  repeats it on every reconnect **[observed in the web app's frames, 2026-11-23; app
  4.66.3]**. `<v>` is `Meteor.settings.public.version`, published on the index page as
  `PUBLIC_SETTINGS.version` in `__meteor_runtime_config__` (4.64.2 on 2026-11-23, 4.66.3
  on 2026-12-31). Every `PermissionMethod` carries `hasMatchingVersionMixin`, which refuses
  a call with `<method>.outdatedClient` when `this.connection.clientVersion` is not that
  version **[app 4.66.3; that `setClientVersion` is what sets it is inferred]**.
  Subscriptions and the accounts login method are unaffected. `ddp_connect` does as the
  web app does: it reads the version off the index page and declares it right after
  `connected`. When that fails a read goes on without it, and a write that is then
  refused gives the reason. Reading the version off the page and declaring it are
  **[live]** (2026-12-31, on a connection with no login: the method answers with no
  error). That a write is then accepted is untested from crude (§11).
- **Rate limit**: method calls beyond roughly two a second are refused with
  `too-many-requests` ("You must wait N seconds") **[reported from a bulk run in the
  web app, 2026-11]**. Meteor's limiter refuses a call before it runs and gives the wait
  in the error's `details.timeToReset`, in ms **[read from Meteor 2.16's source]**, so
  `ddp_call` says so, waits it out and sends the call again, five times at most and
  while its waits come to no more than two minutes. That holds for the calls that
  connect too, since whether the limiter counts them is not known; the declaration of
  the version waits ten seconds at most, as only a write needs it.
- **Version coupling**: Meteor autoupdate (`meteor_autoupdate_clientVersions`) hot-pushes
  a matched client to browsers and force-reloads stale ones; the outdated-client refusal
  above is a separate check on the version a client declares. A standalone DDP client
  is exposed to silent server-side changes on each Sonas release; treat the method
  and pub shapes here as a snapshot of v4.58.6. Monti APM (`engine.montiapm.com`) records
  client traffic, so automated use is visible to the vendor.

The transport is implemented as free functions in `src/crude_sonas/client.py`
(`ws_connect`, `ws_send`, `ws_recv`, `ddp_connect`, `ddp_call`, `ddp_sub`,
`ddp_unsub`, `_pump`). A connection is a plain dict
`{sock, store, id, session, last, undeclared}`; `store` is `{collection: {docId: fields}}`,
built from `added`/`changed`/`removed` messages (minimongo-style), and `undeclared` is
why the client version could not be declared, or None.

---

## 3. Authentication

Login lives in `auth.py` and `SonasClient._ensure` (`client.py`). At a high
level it is a customised Meteor accounts-password login carrying a device
fingerprint, with the Meteor resume token cached under `$XDG_STATE_HOME/crude`
(default `~/.local/state/crude/sonas_token`, mode `0600`) and reused. Read the
code for the wire details.

What Sonas does with a login **[live]**, observed on app v4.64.2, 2026-11-20:

- **A session lasts 25 hours from its login.** The login result carries the end
  as `tokenExpires`. A resume returns the same end and does not move it. Each
  password login starts a new session with its own 25 hours and leaves the
  earlier ones valid, so a session is kept alive past a day only by logging in
  again.
- **A resume is never challenged; a password login is.** Sonas accepts a password
  login only where it holds a verified trust record for the fingerprint and that
  record's location is the one the login comes from. Otherwise it refuses with
  the DDP error `verification-error` and emails the account a link, valid four
  hours. The email names a browser, an OS, an IP address and a country. A
  further refused login inside five minutes sends nothing ("Log in again in N
  minute(s) to resend it"); after that the email is sent again ("We have
  re-sent you an email").
- **Fetching the link is the whole verification.** A plain GET answers with a
  redirect to `/sign-in?verified=true`; no cookie or browser state is involved.
  From then on password logins from that fingerprint and location succeed
  with no email (the result's `type` is `fingerprint`).
- **There is one trust record per fingerprint, and it holds one location.** A
  password login from any other location is refused and replaces the record
  with a pending one for itself, so the location verified before is no longer
  trusted. While the record is pending, every login under the fingerprint is
  refused. The email a later refused login triggers shows that login's
  address, and its link still verifies the location whose login created the
  record.

**The link may be gone.** The web app now signs in with a code **[app 4.66.3]**. On
`verification-error` it asks for six digits from the email ("We have sent you an email
with a code to verify this location & device. Enter it below to sign in. It is valid
for 1 hour.") and calls `login` again with the same arguments and
`verificationCode: "<code>"`; a wrong one is refused with `verification-code-error`. Its
sign-in page no longer deals with a link. Whether the email still carries one is not
known. crude cannot send a code: where only that would do, a machine that Sonas does
not trust yet cannot log in, and `sonas_login` says so.

The last point of the list is why each install mints its own fingerprint
(`client.device_fingerprint`, kept as `sonas_fingerprint` beside the token; a
`[sonas] fingerprint` in the config overrides it). Up to 1.8.0 every install
sent one built-in constant. Two machines on one account then undid each other's
trust with every login, and a machine that polls kept a record pending for all
of them: verification took two rounds, the first link verifying the other
machine's location, and the trust was gone by the next day's login. With a
fingerprint of its own a machine is verified in one round and nothing another
machine does touches its record. An install upgrading from the constant keeps
its cached session until that ends; its next password login is a new device to
Sonas and takes the one verification.

Not yet observed: how long a verified record stands when nothing replaces it,
and whether "location" is the exact IP address or something coarser. A machine
whose address changes should expect the email again until that is known.

`sonas_login` raises on `verification-error` with Sonas's own sentence in the
message. A `too-many-requests` rate limiter also exists, which the cached resume
token avoids. What follows a stale token is a password login, and what may follow that
is the email. So `sonas_resume` does not take the limiter's refusal, an error of the
server's own (500) or a lost connection for one. Any other refusal it does: what Sonas
answers to a token whose session has ended has not been recorded.

---

## 4. Tenant selection

Sonas is multi-tenant. After login, **no tenant is selected**, and tenant-scoped
publications return nothing (`recordsTotal: 0`). Call:

```
selectTenant({ docId: "<tenantId>", loginToken: "<resume-token>" })   # method
```

The server then resolves the current tenant via `getCurrentTenantId()` for that
login token. crude auto-discovers `tenantId` from the logged-in user record
(`user.profile.routes[].tenantId`), overridable with `[sonas] tenant`.

---

## 5. Data access patterns

- **Reads are subscriptions, writes are method calls.** `ddp_sub(name, params)`
  collects documents into `store[collection]` until `ready`; `ddp_call(method,
  [arg])` returns the method result or raises on the DDP `error`.
- **EJSON.** Dates arrive as `{"$date": <epoch-ms>}`; encode the same on the way
  in. `client.date_str()` renders them.
- **Direct publications** take typed params, e.g. `eventsByDateRange(from, to)`
  with two EJSON dates. Some publications ship sparse field sets; pass a Mongo
  **projection object** where the pub accepts one (a projection passed as a *list*
  fails with `Match failed`).
- **The aldeed:tabular two-step** drives every list view (`*List`, etc.). crude makes
  the two calls as the web app does **[app 4.66.3]**, for the filter and order that the
  table's page asks for (§6.4):
  1. `tabular_getInfo(tableName, selector, sort, skip, limit, searchTerm, refreshKey)` →
     publishes one doc into `tabular_records` with `{ids:[...], recordsTotal,
     recordsFiltered}`. It answers at most 100 ids however many `limit` asks for, so
     a longer list is walked by `skip`. The app sends null for no search, and
     `refreshKey` is its own counter, 0 at first.
  2. While that subscription stands, the table's **data pub**, called with
     `(tableName, ids, fields, selector)`: the ids of step 1, `{field: 1}` for each
     field the table is defined with, and the selector of step 1 again. It sends the
     documents, with those fields. A table that names no pub of its own is served by
     aldeed:tabular's `tabular_genericPub`; the others name theirs in their definition,
     such as `usersWithLastLogin` for `UserList` and `eventsComposite` for `EventList`.
     The app calls all of them the same way.
  - A field is the part of a column's `data` before the first dot, or one of the
    table's `extraFields`. The definitions are in the app's script (§6.4): look for
    `name:"<Table>"`.
  - The package is Sonas's own version of aldeed:tabular. In the public ones, 2.1.2 to
    3.0.0, `tabular_getInfo` takes no `refreshKey` and `tabular_genericPub` no selector
    **[read from the package's source]**, so that source does not settle what Sonas's
    server does with them.
  - **The counts are not totals.** A table defined with `skipCount` (`EventList`,
    `EnquiriesList`, `UserList`, `TransactionList`, `FinancialRecordsList`,
    `ReviewList` and fourteen more) is not counted: `recordsTotal` and
    `recordsFiltered` both give the rows up to the end of the page, and one more while
    others follow **[read from the package's source, 2.2.2-rc and 3.0; 2.1 adds the one
    always]**. For the other tables both are the count of the selector's rows. So crude
    walks an uncounted table (`client.UNCOUNTED`) to a page that brings nothing, and
    any other to a short page that reaches the count, and warns when it was sent fewer
    rows than counted. No `tabular_records` document, or a full page of ids it already
    has, ends the command with an error, since the ids so far would read as all of them.
  - **A table can narrow the selector it is sent.** `EventList` merges it over
    `{status: {$in: [1, 2, 5, 6]}}`, the booked and cancelled events, so a selector that
    names no `status` leaves out every enquiry, date-held event and exhausted lead.
    `TemplatesList` and `UserList` add the tenant and what the account may see.
  - **Coming restriction.** aldeed:tabular 2.1.4, 2.2.2-rc.4 and 3.0.0-rc.8, all of
    2026-12-27, let a client's selector and sort name only fields the table is
    defined with, and answer any other with the error `tabular-not-allowed` **[read from
    the package's changelog and source; no sign yet that Sonas runs one of these]**. What
    crude sends stays allowed for `EventList`, which is defined with `status` and
    `enquiryData`. `SuppliersList` is not defined with the `deleted` that its page filters
    by, so there the web app itself would have to change first.
- **Unsub discipline.** Meteor dedupes identical `(name, params)` subscriptions per
  connection: re-subscribing after locally clearing the store returns nothing.
  `ddp_unsub(sid)` after collecting, so a later identical read (e.g.
  read-after-write) re-sends. The client's `read_pub` does this.

---

## 6. Resource map

Tiers: **T1** operational (read+write), **T2** scheduling, **T3** catalog
(read-mostly). Method args are the `validate()` destructured keys; "→" notes
the effect. All **[bundle]** unless marked.

### 6.1 Events (T1): the core record

Reads (publications): `eventsByDateRange(from, to)` **[live]** → events in range
(rich docs: status, type, date/endDate, customers, reference, name, currentMain/
currentAdditional guest counts, weddingData, venueId, config). Per-event detail
pubs: `eventBasicInfo(eventId)` **[live]** (multi-cursor: the event doc, its
venue, and the event's `timelines` doc), `eventNotes(eventId)` **[live]**
(collection `notes`; both pubs are subscribed by the event page rather than from
any statically greppable `subscribe(` call, found by watching the page's WS
frames per §6.4), `eventCustomersInfo(eventId)`, `eventCosts(eventId)`,
`eventTransactions(eventId)` **[live]** (collection `transactions`),
`eventFinancialRecords(eventId)` **[live]** (collection `financial-records`),
`eventTermsAndConditions(eventId)` **[live]** (collection `terms-and-conditions`),
`eventServiceBookings(eventId)` **[live]** (multi-cursor: collection
`service-bookings` plus the referenced `services` docs),
`eventDocs(eventId, documents)` **[live]** (collection `files`; the second
param is the event doc's `documents` id array, carried by `eventBasicInfo`
but not by `eventsByDateRange`), `eventLayouts(eventId)`,
`eventTables(eventId)`, `eventMessages(eventId)` **[live]** (collection
`messages` plus the attachment `files` docs),
`eventActivities(eventId, limit)` **[live]** (collection `activities`; the newest
`limit` entries, and the web app never asks for more than 1000 **[app 4.66.3]**),
`eventActivitiesCount(eventId)`, `guests(eventId)` **[live]** (collection `guests`),
`enquiryData(eventId)`, `tastingBookingsForEvent(eventId)`, `eventPricesAndDrinks(eventId)`.

Lifecycle methods (write):
- `eventCreateEnquiry({doc, calendarEventId?})` **[live]**. The doc is flat
  (EnquiryCreationSchema): required `venueId`, `email`, `firstname`, `lastname`,
  `enquiryData: {date}` (= when the enquiry was made, an EJSON date); optional
  `type`, `reference`, `telephone`, `company`, and in `enquiryData`: `sourceId`,
  `heardAboutUsId`, `dateDesired` (free text), `budget`, `accommodation`.
  firstname/lastname/email become the main customer. Returns the new event id.
  The new event has **no date** until `eventHoldDate`/`eventChangeDate` sets one.
  Schema-validation failures come back as opaque 500s, not Match errors, so
  discover doc shapes from the dynamic-import chunk (§6.4), not by iterating.
- `eventCreateEnquiryWithMessage({venueId, ...})`, `eventCreateConfirmed({customer, event})`
- `eventChangeStatus({eventId, toStatus})` **[live]** (0↔3, 4→0 verified; →2
  Cancelled is a silent no-op: result ok, status unchanged; cancellation needs
  the workflow method), `eventCanChangeStatus({eventId, toStatus})` (read)
  **[live]**: returns null for "no objection", even for nonsensical transitions;
  the real gate is server-side in `eventChangeStatus`.
- `eventChangeDate({eventId, date, eventEndDate?, areaIds?, ceremonyDate?})` **[live]**,
  `eventHoldDate({...same...})` **[live]**. Dates are EJSON; the server
  reinterprets the sent instant's calendar day in the **venue timezone** and
  stores venue-local day bounds (so UTC-midnight in, `date` = local 00:00,
  `endDate` auto-set to local 23:59:59.999). crude sends a typed date as
  midnight in the venue's zone and `date_str` renders in the same zone, so a
  day reads as stored on any machine; the zone is the `timezone` the config
  names under `[sonas]`, else at the top level, else the machine's. `areaIds` is `Match.Maybe([id])`: omitting it works; re-send
  the event's current areas to keep them reserved. change-date keeps the
  status; hold-date sets DateOnHold.
- `eventPreConfirm({eventId, data, transactions, welcomeTemplateId, termsAndConditions, paymentPlanId, timelineId, fileIds})`
- `eventExhaustEnquiry({eventId, doc})` **[live]** (doc keys both optional:
  `{reasonNotBookedId?, venueBookedId?}`; sets status 4 and clears the date),
  `changeEnquiryVenue({eventId, venueId})`
- `eventCancelWithWorkflow({eventId, reasonSlug, note?, cancelFutureCharges, revokePortalAccess})`
  (keys confirmed from the dynamic chunk's validator; **not called**: O-class,
  may stop charges and revoke portal access, see §11),
  `eventDelete({eventId})` **[live]**,
  `eventRestore({eventId})` (wire shape accepted; refused for this account,
  which lacks `events.general.to-confirmed-pending`, so a deleted event is
  gone for us).

Status moves that leave date-holding clear `date` (3→0 releases the held date,
exhaust clears it too); `eventsByDateRange` only returns dated events, so a
date-less enquiry is invisible to `event list`. Find it via the `EventList`
tabular read with an explicit `status` selector (e.g. `{status: {$in: [0..7]},
"customers.firstname": ...}`), which overrides the table's default filter (§5).

General update (write): `eventUpdateGeneralSection({modifier, eventId})` **[live]**
(Mongo modifier, e.g. `{$set:{name:...}}`; `event set-source` sends
`{$set: {"enquiryData.sourceId": <categoryId>}}`, a key of the schema the method checks
it against **[app 4.66.3]**, which works from the web app's own connection and has not
been run from crude), `eventUpdateCosts({eventId, doc})`,
`eventUpdateWedding({eventMod, eventId, guestModifiers})`,
`eventUpdateCeremonyNotes({eventId, notes})`, `eventUpdateBrandingSection({eventId, doc})`,
`eventSetSectionStatus({eventId, sectionId, status})`, `eventRecalcAggregatedData({eventId})`.

Customers (write): `eventInviteCustomer({eventId, customer})`,
`eventRemoveCustomer({eventId, userId})`, `eventSetCustomerAsMain({eventId, userId})`,
`eventGiveCustomerAccess({eventId, userId, templateId})`,
`eventRevokeCustomerAccess({eventId, userId})`, `eventEditInvitedCustomer({eventId, userId, modifier})`,
`eventUpdateCustomerMarketingPermission({eventId, userId, marketingPermission})`.

Guests: named guests are docs in collection `guests` (one per guest, served by the
`guests(eventId)` pub); the headcount (`currentMain`/`currentAdditional` on the
event) is a separate record. Writes:
- `eventAddGuest({eventId, data})` **[live]**: data is EventGuestAddSchema:
  `firstname`, `lastname` (required), `role` (free text), `category`
  (EventGuestCategoryEnum §7), `type` (EventGuestTypeEnum §7), `attendingStatus`
  (EventGuestAttendingStatusEnum §7). The last three carry schema defaults
  (Main, Adult, Yes) but `validate()` runs without clean, so crude sends them
  explicitly (omission untried). Returns the new guest id. Adding an attending
  guest auto-increments the matching headcount type; deleting does not decrement.
- `eventUpdateGuest({eventId, guestId, modifier})` **[live]**: Mongo modifier over
  EventGuestCoreSchema fields (the add fields plus title, middleNames,
  preferredName, dateOfBirth, nationality, email, phone, landline, address,
  responsibleGuestId, partnerIndex, specialRequirements, notes, allergies,
  dietaryRestriction, airborneSensitivity, menuChoice, tasks).
- `eventDeleteGuest({eventId, guestId})` **[live]**, `eventDeleteGuests({eventId, guestIds})`,
  `eventImportGuests({eventId, entries, detail})`.
- `eventUpdateGuestNumbers({eventId, modifier})` **[live]**: Mongo modifier over
  `{currentMain: {adults, teenagers, children, infants, suppliers}}` (integers ≥0;
  `currentAdditional` likewise, valid only when `config.allowAdditionalGuests`),
  e.g. `{$set: {"currentMain.adults": 80}}`. A count below the named guestlist's
  total for that type is refused: the method **returns** `{error: ...}` as its
  result (no DDP error) and applies nothing.
- `eventAssignGuestAttendances({eventId, guestIds, status})`, `eventAssignGuestChoices({eventId, guestIds})`.

Notes: one doc per note in collection `notes` (NoteSchema: `sectionId` slug §7,
`author` (set server-side to the staff name), `text`, `eventId`, `venueId`,
`tenantId`, audit fields), served per event by `eventNotes(eventId)` **[live]**
and tenant-wide by the `NotesList` tabular (default selector: current tenant,
`deleted != true`). Writes:
- `eventAddNote({eventId, text, sectionId?})` **[live]**: returns the note id;
  omitted sectionId defaults server-side to `notes`; an explicit slug
  (e.g. `general`) is stored as sent.
- `eventUpdateNote({noteId, text, calendarEventId?})` **[live]** (text
  replacement verified; calendarEventId untried), `eventRemoveNote({noteId})` **[live]**.

Timeline: an event's entries live in one doc per event in collection `timelines`
(`{eventId, venueId, tenantId, entries: [...]}`), created lazily by the first
entry write and kept (empty) after the last entry's deletion; tenant timeline
templates are eventId-less docs in the same collection. The bare `timelines` pub
**[live]** serves the templates name-only (no entries field); the event's doc
arrives with full entries via `eventBasicInfo(eventId)` **[live]**; a single
template with entries via `timeline(timelineId)` **[bundle]**. Entry shape
(TimelineEntryCreateSchema): `type` (TimelineEntryTypeEnum §7), `time` (EJSON,
required when Absolute; stored as sent, no venue-timezone rewriting),
`timeRefId` (required when Relative; the constant `c3r3mnyT7m3L7n355` anchors
RelativeToCeremony), `relOffsetMinutes` (required when Relative or
RelativeToCeremony, negative = before), `durationMinutes?`, `description`
(required), `notes?` (HTML), `readOnly?`, `staffOnly?`, `sectionId` (slug §7,
defaults to `timeline`). Writes:
- `eventAddNewTimelineEntry({eventId, entry})` **[live]**: returns the entry id
  (absolute and relative forms both verified).
- `eventEditTimelineEntry({eventId, entryId, entry})` **[live]**: entry is a
  full replacement document, not a Mongo modifier.
- `eventDeleteTimelineEntry({eventId, timelineEntryId})` **[live]**: reports
  success for unknown entry ids too, so read after deleting.
- `eventImportTimeline({eventId, timelineId})` **[live]**: appends the
  template's entries to the event under fresh entry ids; revert = delete them
  one by one.

Seating / layouts (write): `eventReserveTable({tableId, eventId})`,
`eventFreeTable({eventTableId, eventId})`, `eventReassignGuestToTable({guestId, oldEventTableId, newEventTableId, eventId, newIndex})`,
`eventAddLayout({layout, eventId})`, `eventEditLayout({layoutId, modifier})`, `eventRemoveLayout({layoutId})`.

Menu / drinks (write): `eventChangeFoodMenu({foodMenuId, eventId})`,
`eventChangeDrinksMenu({packageId, eventId})`, `eventUpdateMenuChoice({eventId, choiceData})`,
`eventUpdateDrinkChoice({eventId, choices, notes, serviceTimes})`, `eventSetBarOption({eventId, data, timelineEntries})`.

Documents (write): `eventAddDoc({docId, fileObj})`, `eventDeleteDoc({docId, fileId})`
**[chunk]** (docId = the file's `containerId`; not called, §11),
`eventChangeDocName({docId, fileId, newName, staffOnly})`, `eventGetDocumentLinks({docId, fileIds})` (read).

Service bookings: one doc per booking in collection `service-bookings`
(`{eventId, serviceId, status, selectedOptions, questionsAndAnswers, from?, to?,
timelineLinkId?}`). Writes:
- `eventAddServiceBooking({eventId, serviceId, selectedOptions, questions})` **[live]**:
  selectedOptions is one or more SelectedOptionSchema objects: the service
  option's `_id`, `name`, `internalName?`, `description`, `price?` (omitted
  price = on quote) plus `quantity` (integer ≥0; ≥1 on at least one option)
  and optional `included`, `guestIds`; `questions` is `{question, answer?}`
  pairs, stored on the doc as `questionsAndAnswers`. Creates the booking at
  status 1 Pending with no transaction or timeline side effect (trialed on the
  harness; every service in this tenant is in-house, `supplierId` unset, so no
  supplier notification was possible). Works on an enquiry-status event even
  though the UI shows no Suppliers section for enquiries.
- `eventEditServiceBooking({eventId, bookingId, selectedOptions, questions})` **[live]**:
  selectedOptions is a full replacement array.
- `eventCancelServiceBooking({eventId, bookingId})` **[live]**: sets status 3
  and keeps the doc. No booking delete method exists, so a cancelled booking
  is a permanent record (list UIs hide cancelled bookings behind a "Show
  Cancelled" toggle).
- `eventConfirmServiceBooking({eventId, bookingId})` (**not called**, O-class:
  confirming is the step most likely to notify a supplier and raise the
  service's deposit charge; the effect is server-side and was unobservable on
  this supplier-less tenant).

Finance (write; all **[chunk]**, none called: finance/Xero coupling, §11). The
transaction-create docs share a base: `amount` (≥ 0, required), `dueDate`
(EJSON date, required), `description?`:
- `makeChargeTransaction({eventId, doc})`: doc (CreateChargeSchema) adds
  `categoryId?` (a `charges`-tag category id) and `sectionId?` (slug from the
  manual-charge subset: general, wedding, tasting-date, menu-choice, order,
  bar, transactions, guests, suppliers; required once categoryId is set).
- `makeDiscountTransaction({eventId, doc})`: doc is the base alone.
- `makeRefundTransaction({eventId, doc})`: doc adds required `method`
  (PaymentMethod §7) and `financialRecordId`.
- `makeSecurityDepositTransaction({eventId, doc})`: doc adds required
  `categoryId` and `sectionId`.
- `createPaymentTransaction({eventId, financialRecordId, method, amount,
  description?})`: flat typed args, no doc; description is the one optional.
- `createCreditNote({eventId, doc})`: doc is `{entries: [{_id,
  amountToCredit ≥ 0}], financialRecordId, date, dueDate ≥ date}`.
- `approveTransaction({transactionId})`; `cancelTransaction({transactionId})`
  (the server refuses non-cancellable ones; cancelling a payment or refund
  needs the void-credit permission); `reviseTransaction({transactionId,
  modifier})` (modifier over dueDate/description/amount, `$set.amount` > 0);
  `generateFinancialRecordDocument({financialRecordId})` (the artifact is
  visible in the customer portal); `toggleEventSkipXeroJournal({eventId})`;
  `paymentPlanCreate`; `paymentPlanUpdate({docId, modifier})`;
  `paymentPlanDelete({docId})`.

Terms (write): `termsCreate({doc})` **[chunk]** (doc picks `name`, `text`,
`required`, `type`, `category`, `channel` + `eventId`; `text` is the policy body,
a String field projected out of the read pub below; exposed as `terms create`,
decoded but not live-trialed, §11), `termsDelete({termsId})` **[chunk]** (exposed
as `terms delete`, §11), `termsAcceptPending({eventId})` **[chunk]** (accepts
every pending terms record on the event: contract state, not called, §11),
`termsAnswer({termsId, answer})` and `termsAnswerMultiple({termsId, answer})`
**[chunk]** (the server's `validate` requires `answer` to be the status enum
Accepted (1) or Rejected (2); exposed as `terms answer`, §11), `termsView({termsId})`
and `termsGeneratePDF({termsId})` **[chunk]**.

Messaging (write): `eventCreateDraftMessage({eventId})`, `eventUpdateDraftMessage({messageId, message})`,
`eventSaveMessage({messageId, message})`, `eventSendEmailTemplate({templateId, eventId, userId})`
**[chunk]** (sends real mail to the customer, not called, §11),
`eventMarkMessageAsOpened({eventId, messageId})`.

Activities: one doc per entry in collection `activities` (readable `text`,
`section`, integer `type` code, `verifiedById`/`verifiedDate`), served by
`eventActivities(eventId, limit)`. An actor's own activities arrive already
verified, so a flip false→true was not demonstrable on the harness. Writes:
`eventAddCalledClientActivity({eventId, noteText?})`,
`eventVerifyActivity({activityId})` **[live]** (re-stamps `verifiedDate`),
`eventVerifyAllActivities({eventId})` **[live]** (accepted; targets unverified
entries), `tenantVerifyActivities(...)`. Tenant-wide reads: the
`SystemActivities` table → `activitiesWithExtra` data pub; the selector for
unverified activities is `{verifiedById: null}`.

Export: `exportEvents({clientSelector, extension, mode})`, `tenantImportEvents({entries, detail})`.

### 6.2 Availability & bookings (T2)

Publications: `availabilityByDateRange(from, to)` **[live]** (collection
`availability`, plus the range's `calendar-events`), `calendarEventsByDateRange(from, to)`
**[live]** (collection `calendar-events`, plus the linked `events`),
`calendarEvent(calendarEventId)` **[live]** (the doc plus its `activities`),
`tastingEventsByDateRange(from, to)` **[live]** (collection `tasting-events`;
this tenant has none, so the doc shape is from TastingEventSchema only),
`calendarEventsByDateRangeForAvailability(from, to, venueIds, availabilityTypes)`,
`tastingBookingsForEvent(eventId)`, `tastingBookingsByTasting(tastingEventId)`.

Appointments (collection `calendar-events`):
- `calendarEventCreate(doc)` **[live]**: the arg is the flat
  CalendarEventCreateSchema doc, no wrapper (idSource `venueId`). Required
  `venueId`, `type` (CalendarEventTypeEnum §7), `start` (EJSON); optional `end`
  (≥ start + 15 min when set), `title`, `staffId` (1–2 user ids), `eventId`,
  `allDay`, `weatherType`, `attended`, `attendants`. Returns the new id. The
  schema has no notification field; reminder mail belongs to the customer
  appointment types (`sendsRemindersTypes()`: ShowAround, Meeting, ItemDelivery,
  CustomAppointment1–3) and to the separate `eventCreateCalendarEvent({eventId,
  data})` path, whose simplified schema carries an `emailTemplateId`. Trialed as
  an InternalMeeting with no event link, the plain staff-calendar shape.
- `calendarEventUpdate({id, modifier})` **[live]**: Mongo modifier over
  CalendarEventSchema fields, but the server needs `$set.start` and `$set.end`
  together in every modifier; a title-only or start-only `$set` passes schema
  validation and then fails with an opaque `method-exec-err`.
- `calendarEventDelete({id})` **[live]**; refused from crude as
  `calendarEventDelete.outdatedClient` on 2026-11-23, when the same call from the
  web app's own connection succeeded (see §11 on outdated-client refusals),
  `calendarEventSetAttendance({calendarEventId, eventId, attended, noteText})`,
  `eventCreateCalendarEvent({eventId, data})`, `eventUpdateCalendarEvent({calendarEventId, modifier})`,
  `eventDeleteCalendarEvent({calendarEventId})`, `eventCancelAppointment({calendarEventId, eventId})`.

Availability windows (collection `availability`): recurring bookable-slot
definitions the public appointment-booking widget offers, not internal date
blocks (a block is an `exceptions` entry inside a window). **Not called** for
that reason (O-class, public-widget visibility); shapes from the chunk:
- `createAvailability({doc})`: doc is AvailabilityCoreSchema: `title`,
  `availableFor` (CalendarEventTypeEnum `availabilityValues()`: ShowAround,
  Meeting, ItemDelivery, CustomAppointment1–3, Ceremony), `from`/`to` (EJSON,
  to > from + 30 min), `defaultStaffId`, `availability` (array of `{day`
  (DaysEnum: 1–7 Mon–Sun, 10 Weekdays, 11 Weekends, 12 EveryDay), `start`
  "HH:MM", `end?` "HH:MM", `slotDuration` ≥15, `bufferBetweenSlots` 0–720,
  `bookingsPerSlot` 1–999, `onlyEventTypes?`, `exceptEventTypes?}`),
  `exceptions?` (array of `{start, end, title?}` EJSON spans), `venueId`,
  `minTimeBeforeBooking` 0–999.
- `updateAvailability({availabilityId, modifier})`: modifier over
  AvailabilityUpdateSchema (the core minus venueId/availableFor/defaultStaffId);
  exceptions must fall inside `$set.from`..`$set.to`. **[live from the web
  app's own connection]** A `$set` of `availability` alone is refused with
  `Error with updateAvailability`; it succeeds with `title`, `from`, `to` and
  `exceptions` set alongside it at their current values.
- `deleteAvailability({availabilityId})`.
- `getVenueAvailability({venueId, eventId, startDate, endDate, eventType})` (read).

Tastings: tasting events are venue-hosted slots (TastingEventCoreSchema: `type`,
`venueId`, `permittedVenueIds?`, `staffOnly?`, `permittedProductMenuIds?`,
`startTime`, `timeInterval` 1–300, `capacityPerSlot`, ...); bookings put an
event's couple into a slot. **Not called** (the server side may mail the couple,
and the booking's optional `transactionId` hints finance coupling); shapes from
the chunk:
- `eventAddTastingBooking({previousBookingId?, booking})`: booking is
  TastingBookingNHSchema: required `tastingEventId`, `tastingSlot` (integer slot
  index), `eventId`, `foodToTaste` (string array), `numberAttending`; optional
  `wineToTaste`, `transactionId`, `notes` (`{subType, text}` array), `attended`,
  `dietaryRestriction`, `allergies`, `airborneSensitivity`, `bookingNotes`.
- `eventCancelBooking({bookingId})`: the tasting-booking cancel, despite the
  event-sounding name (it lives in tasting-bookings/methods.ts, zone
  TastingBookings).
- `tastingEventCreate({doc})`, `tastingEventUpdate({tastingEventId, mod})`,
  `tastingEventDelete({tastingEventId})`,
  `tastingEventSetAttendance({tastingEventId, tastingBookingId, attended})`.

Calendar plumbing: `tenantUpdateCalendars({modifier})`,
`exportPublicCalendar({venueId})`, `exportPrivateCalendar({venueId})`.

### 6.3 Leads & enquiry pipeline (T1/T3)

Enquiry option lists (enquiry source, "heard about us", reason-not-booked) are
tag-partitioned entries in the shared `Categories` collection, read via the
`categories(tenantId)` pub **[live]** (collection `categories`), which sends them all
at once. `category list` and `get` read it too, not the `CategoriesList` table. CRUD via
`categoryAddTag({categoryTag, name})`,
`categoryUpdateTag({categoryId, newName})`, `categoryDeleteTag({categoryId})`,
`categoryRestoreTag({categoryId})`, `categoryMergeTag({srcId, destId})`,
`categoryCheckTagUsage({categoryId})` (read). `categoryTag` ∈ `enquiry_source`,
`heard_about_us`, `reason_not_booked`, `other_venues`. `status` is 1 Active,
2 Suggested or 3 Hidden, and the web app's forms offer the active ones **[app 4.66.3]**,
as `event set-source` does. `event leads` counts by any.

Leads by source: `event leads` counts enquiries whose `enquiryData.sourceId` is
a given `enquiry_source` category (resolved from its name), by enquiry date
(`enquiryData.date`, not the wedding date). It counts the ids of the `EventList` table
(§5) under the selector `{status, enquiryData.sourceId, enquiryData.date}`, so it
reaches the date-less fresh enquiries `event list` cannot (§6.1). `status` names all
eight statuses when `--status` does not narrow them: a selector without one is held to
booked and cancelled events, which is how the count came out at 2 of 332 up to 1.8.1.
`--list` and `--json` read the leads themselves with the ids, a page at a time from the
table's data pub `eventsComposite` (§5), and any that it leaves out from
`eventBasicInfo`, one by one. That takes some 3 seconds each, so 332 leads would take a
quarter of an hour that way; by the page they take 20 seconds.
This is the read-only substitute for the unexposed `reportGenerate`
`SalesFunnel`/`EventMarketing` reports below.

Web-intake forms: `createTenantExternalForm`, `updateTenantExternalForm({formId, doc})`,
`cloneTenantExternalForm({formId})`, `deleteTenantExternalForm({formId})`.

Reports: `reportsBasicInfo` **[live]** (no params; collection `reports`, fields
`name` and `type` only) and `report(reportId)` **[live]** (the full definition
with its `queryLines`) drive `report list`/`get`; `reports(venueId)` (pub);
`reportCreate({doc})`, `reportUpdate({docId, modifier})`, `reportClone({docId})`,
`reportDelete({docId})`, `reportGenerate({reportId})`. Report types include
`SalesFunnel` and `EventMarketing`.

### 6.4 Catalog & config (T3)

`crude-sonas <resource> list` reads the table of the web app's page for it (§5), and
`get` the publication that the page of one record reads, which takes its id **[app
4.66.3]**. The fields of a list, its filter and its order are in `client.TABLES`.

| resource | table | data pub | collection | one record |
|---|---|---|---|---|
| `supplier` | `SuppliersList` | `tabular_genericPub` | `suppliers` | `supplier` |
| `service` | `ServiceList` | `tabular_genericPub` | `services` | `service` |
| `drinks-package` | `DrinksList` | `tabular_genericPub` | `drinks` | `drink` |
| `package` | `PackageList` | `tabular_genericPub` | `price-lists` | `package` |
| `template` | `TemplatesList` | `tabular_genericPub` | `templates` | `emailTemplate` |
| `venue` | `VenueList` | `tabular_genericPub` | `venues` | `venue` |
| `user` | `UserList` | `usersWithLastLogin` | `users` | `user` |

`category` reads the `categories(tenantId)` publication for both (§6.3).

**Deleted records.** The pages of suppliers, services and packages open on the active
ones, with the selector `{deleted: {$ne: true}}`. crude lists suppliers like that, since
a row of `SuppliersList` does not carry `deleted` and a deleted one would pass for
current. A service or package carries it, and crude lists them all with a Deleted
column, as those pages do at "All". `get` shows any. The page of templates is one
venue's; crude sends no venue, which the table's definition reads as every venue the
account may see.

What a record's publication sends is the server's to decide and has not been seen: it
should hold what the page shows, a service's options and a template's body among it.

From July 2026 up to 1.8.1 these lists came back empty: the ids arrived and no
document did (`CategoriesList` 2026-07-24; `PackageList`, `ServiceList` and
`DrinksList` 2026-08-15; the other four were not tried). crude gave the data pub at
most three arguments, with a field list naming nothing, and asked `tabular_genericPub`
for the users as well. The web app gives it four and names the fields. What the server
answered crude was not recorded, so which of these it minds is not known. crude now
sends the web app's request, and warns with the server's reason when a record does not
arrive; it has not been run against the server (§11).

The tables declare `searching: false` and ignore `tabular_getInfo`'s searchTerm
(confirmed live: counts stay unfiltered; on `EventList` the same term does change the
counts), so crude's `--search` reads every row and filters them client-side, over the
fields a list carries.

The server does not send again what the connection already holds, and that is the
logged-in user's own `users` doc from the login on: a field that came with it stays as
it came, even where the later publication has more of it. So `read_by_id` takes
documents from the store, not only from what is newly sent. It also says which were
held before, for `user get` to warn that this one may be shown in part, and whether
anything was sent at all, or a publication that answers nothing would seem to deliver
this one user.

`template` is the one catalog resource with a write verb. `template edit`
(`templateUpdate({templateId, modifier})` **[live]**) applies a Mongo modifier
validated against the templates schema in modifier mode; settable keys are
`name`, `subject` (String ≤255), `body` (String), `style`, `footerTemplateId`,
`attachments`, `categories`. Trialed by a reversible `$set.subject` on a real
template (read-before → edit → read-after → revert → read-again; body untouched).
The template `type` is an integer enum defined in the Sonas codebase, so its
values are identical for every tenant (Sonas is one multi-tenant app; only a
Sonas release would renumber them, never a per-venue setting). On the current
build **type 8 is the venue T&C/policy template**, whose `body` is the master
policy text. Each event's per-event terms
record (`eventTermsAndConditions`, §6.1) is an instance of a type-8 template, so
editing that template's `body` is how the version new couples sign is updated;
the per-event `terms` verbs touch only one couple's already-sent copy. One
server guard: an `EventWelcome`-type template's `body` must keep the
`{{loginInstructions}}` token, so a `$set` dropping it is refused (irrelevant to
type-8 policies).

Tables with no crude-sonas verbs: `FormsList`, `UserRoleList`, `TransactionList`
(`transactionsWithEventDate`), `FinancialRecordsList` (`financialRecordsWithEventDate`),
`Inbox` (`messagesWithExtra`), `ReviewList` (`reviewsComposite`), `WorkflowsList`
(`workflowsExtraInfo`), `AuditLogList` (`auditLogComposite`, collection `audit-logs`).
To read one, add its definition to `client.TABLES`.

**Where the definitions are.** The index page names one script of Sonas's,
`/<hash>.js?meteor_js_resource=true`, a plain unauthenticated URL. It holds the whole
app: the tables, the method validators, the schemas and the pages with the publications
they subscribe to (~16 MB **[app 4.66.3]**). `curl` it and grep. On v4.58.6 that script
was the loader alone (~1.3 MB) and the rest came as a dynamic-import chunk whose
address only a browser showed (CDP `Debugger.scriptParsed`, or DevTools → Sources),
which a later release may bring back; this document calls either one the chunk.

- `name:"<Table>"` finds a table: its `pub`, `collection`, `extraFields`, `columns`,
  `skipCount` and what it does to a selector (`selector`, `changeSelector`).
- `actionSubscriptions:[` and `subscribe("` find the publications a page reads, with
  their params.
- `name:"<method>",validate` finds a method: the `validate()` body picks the keys (e.g.
  `termsCreate` picks `name,category,channel,required,type,text,eventId`), and it is
  re-exported under `n.export({<method>:()=>...})`.
- `<Name>Schema` definitions resolve the composed `doc` shapes (this is how
  `eventCreateEnquiry`'s doc was decoded, §6.1).

Prefer this over live iteration for any schema-validated method: those return opaque
500s, not Match errors. For plain `check()` methods, the live DDP error does name the
failing Match. From a logged-in client the live list of methods is
`Object.keys(Meteor.connection._methodHandlers)`; a handler's `.toString()` is the
generic relay stub, since validation is server-side. Watching the real call in the
logged-in browser's DevTools (Network → WS frames) remains the route for observing side
effects.

---

## 7. Data model & enums

`EventStatusEnum`: 0 Enquiry, 1 Confirmed, 2 Cancelled, 3 DateOnHold, 4 Exhausted,
5 ConfirmedPending, 6 Completed, 7 Idle. (Enquiry-group {0,3,4,7}; event-group {1,5,6}; 2 cancelled.)

`EventTypeEnum` (wedding subset): 0 Wedding, 1 Blessing, 10 RenewalOfVows,
13 TwilightWedding, 14 IntimateWedding, 18 Engagement, 19 CommitmentCeremony,
23 Elopement, 32 Reception, 55 CeremonyOnly, 58 WeddingReception (plus non-wedding
types: 2 Corporate, 5 Party, 7 Conference, etc.). `isWedding()` ⊇ {0,1,10,13,14,18,19,22,23,48,50,55,57,58}.

`TransactionKind`: 1 Charge, 2 Payment, 3 Refund, 4 Discount, 5 PaymentMethodFee.
`TransactionStatus`: 0 Accepted, 1 Failed, 2 Cancelled, 3 Pending.
`FinancialRecordType`: 1 Proforma, 2 Invoice, 3 CreditNote.
`FinancialRecordStatus`: 1 Valid, 4 Cancelled, 5 Draft.
`PaymentMethod` (transaction `method`): 0 Cash, 1 Card, 2 Cheque, 3 Transfer,
4 DirectDebit, 5 EscrowAccount, 6 OnlineBankTransfer, 100 Other.
`CalendarEventType`: 0 ShowAround, 1 Meeting, 2 Holiday, 3 OpenDay, 5 ItemDelivery,
6 Tasting, 7 Maintenance, 8 PhotoShoot, 9 Accommodation, 10 Ceremony,
11 InternalMeeting, 12–14 CustomAppointment1–3, 100 RegularEvent. Subsets:
`sendsRemindersTypes()` = {0, 1, 5, 12, 13, 14} (the customer appointment kinds);
`hasAttendees()` = {3}; `createOnCalendarTypes()` (staff-created entries) =
{2, 3, 7, 8, 9, 11}; `availabilityValues()` = {0, 1, 5, 10, 12, 13, 14}.
`MessageStatus`: 0 Incoming, 1 Received, 2 Outgoing, 3 Sent, 4 Delivered, 7 Opened, 9 Draft.
`MessageTransport`: 0 Internal, 1 Email.
`TermsAndConditionsStatus`: 0 Waiting, 1 Accepted, 2 Rejected.
`ServiceBooking status`: 1 Pending, 2 Booked, 3 Cancelled.
`AuditLogType` (collection `audit-logs`, field `type`): 1 Insert, 2 Update, 3 Delete.
`EventGuestTypeEnum` (strings): Adult, Teenager, Child, Infant, Supplier; the
matching headcount keys are adults, teenagers, children, infants, suppliers.
`EventGuestCategoryEnum` (strings): Main, Additional.
`EventGuestAttendingStatusEnum`: 0 Yes, 1 No, 2 Maybe.
`TimelineEntryTypeEnum`: 0 Relative, 1 Absolute, 2 RelativeToCeremony (2 exists
but is outside `values()`, so schema validation rejects it on create; the client
rewrites such entries to Relative with timeRefId `c3r3mnyT7m3L7n355`).
`EventSectionEnum` (string slugs, not integers): general, wedding, package,
tasting-date, menu-choice, order, bar, notes, activities, chat, transactions,
documents, guests, overview, costs, timeline, suppliers, items, terms, people,
home, reviews, branding, audit-log, related, layouts, seating-plan, workflows.
Used as `sectionId` in notes, timeline entries, and `eventSetSectionStatus`.

Event document (from `eventsByDateRange`): `status`, `type`, `date`/`endDate`/`ceremonyDate`
(EJSON), `customers:[{firstname, lastname, main, userId}]`, `reference`, `name`,
`venueId`, `tenantId`, `currentMain`/`currentAdditional`/`includedMain`/`includedAdditional`
(`{adults, teenagers, children, infants, suppliers}`), `areaIds`/`reservedAreaIds`,
`enquiryData`, `weddingData`, `config`.

Transaction document (from `eventTransactions`): `kind`, `status`, `type`
(0 Credit, 1 Debit, 2 Escrow), `amount`, `method` (payments only), `dueDate`,
`description`, `sectionId`, `financialRecordId` (once invoiced),
`amountDistribution` (per-category split), `systemGenerated`, audit fields.

Financial-record document (from `eventFinancialRecords`): `type`, `status`,
`reference` (e.g. `INV-HR-000018`), `date`/`dueDate`, `entries` (line items
with `transactionId` and tax/discount breakdown), `subTotals`, `totalAmount`,
`totalPaid`, `clientId`.

Message document (from `eventMessages`): `status`, `transport`, `author`,
`subject`, `bodyPreview`, `sender`/`recipient`/`otherRecipients`, `inReplyToId`,
`attachments` (file ids), `log`, `externalId`, `categories`, `tags`.

Terms record (from `eventTermsAndConditions`): `name`, `required`, `status`,
`category`, `type`, `channel`, `answeredAt`/`answeredBy`/`answeredByName`. The
record also carries `text` (the policy body, String), which the read pub
projects out; it is set through `termsCreate`/`termsAnswerMultiple` (§6.1) and is
the field a policy edit changes.

File document (from `eventDocs` and `eventMessages`): `name`/`displayName`,
`type` (the container kind, e.g. `messages`, `documents`), `contentType`,
`size`, `containerId`, `references`, `status`.

---

## 8. CLI surface

Grammar: `crude-sonas <resource> <verb>`. Reads are subscriptions, writes are
DDP method calls. Conventions: `--json` on every read; destructive verbs prompt
for confirmation unless `--yes`; nested method payloads are accepted as
`--data <json>`, `-f <file>`, or stdin; verbs that map to a never-invoked
method say "(unverified; see docs/sonas.md §6)" in their `--help`.

The verb list itself has one home: `crude-sonas --help` (and each sub-app's
`--help`), mirrored for AI use in the `## crude-sonas` block of
`crude_common/claude_command.py`. Resources covered: `event`, `guest`,
`timeline`, `note`, `transaction`, `invoice`, `service-booking`, `message`,
`document`, `terms`, `activity`, `appointment`, `availability`, `tasting`, and
the §6.4 catalog (`supplier`, `service`, `drinks-package`, `package`,
`template`, `category`, `venue`, `user`, `report`).

Not covered: `document add` (`eventAddDoc`: the fileObj comes from the §2
upload sidecar, unexplored), reviews, platform-contracts, workflows, forms
(all four marginal on this account: 0–4 records each).

---

## 9. Implementation

`src/crude_sonas/`:
- `client.py`: DDP transport (free functions) plus `SonasClient` (session,
  creds, tenant). `read_pub` (subscribe/collect/unsub, with collection
  auto-detect), `read_by_id` (the same for documents asked for by id), and over it
  `read_tabular` (the §5 two-step for a table in `TABLES`) and `read_record` (one
  document), are the read primitives;
  `call(method, *args)` is the write primitive.
- `auth.py`: `sonas_login` (login plus device-verification guidance) and
  `sonas_resume`.
- `cli.py`: Typer app, one sub-app per resource over shared command bodies
  (`_pub_list`, `_catalog_list`, `_do_call`, `_read_data`, `_emit`,
  `_emit_record`); the §6.4 catalog sub-apps come from a factory over a spec
  table.

To add a resource: a read is `read_pub`/`read_tabular` plus a sub-app command
that picks columns; a write is `_do_call("<method>", {<args from §6>})`. For a
method whose payload is a composed schema, decode the shape from the
dynamic-import chunk first (§6.4): schema-validation failures are opaque 500s,
and only plain `check()` methods return a Match error naming the failing key.
Trial any new write per the §11 policy.

---

## 10. Setup

1. Fill in the `[sonas]` section following the `crude config-sample` output.
2. The first run mints this install's device fingerprint, and Sonas answers its
   login with the verification email (§3). Open the newest link once and re-run.
   Runs resume from the cached token for the session's 25 hours; a later run
   logs in again, with no email while Sonas still trusts this machine at this
   location.

---

## 11. Verification status and open gaps

**Write-testing policy.** Live-trial a write only when certain it is safe and
reversible. The standard harness is a throwaway test enquiry, named so staff
recognise it as a test (e.g. "CRUDE TEST (ignore)"), created via
`eventCreateEnquiry` and deleted when done. Trial protocol per method:
read-before → call → read-after → revert → read-again. Before the first call of
an uncertain method, watch the real action's WS frames in the logged-in browser
(read-only) to learn the payload and spot side effects (mail templates, finance
documents). When unsure whether a call is destructive or externally visible
(sends mail, touches finance/Xero, alters contract state), do not call it: ship
the verb with its payload accepted but marked unverified in `--help`, keep its
[bundle]/[chunk] marker in §6, and list it below.

To trial a write, create a fresh harness with `event create-enquiry` (name it
"CRUDE TEST (ignore)", far-future date) and `event delete` it when done.
`eventRestore` is permission-gated for this account (§6.1), so deletion is
one-way. Trial residue rides the harness event and leaves view with it: a
cancelled service booking cannot be deleted (§6.1), and trial actions accrue
activity records, but neither shows in the enquiry's UI view and the delete
retires them together.

- Method args behind composed/external validators (still open:
  `paymentPlanCreate`) are not destructured in the loader bundle.
  Resolve them from the dynamic-import chunk's schema definitions (§6.4, the
  route that decoded `eventCreateEnquiry`'s doc, the guest `data`, the
  timeline `entry`, and the §6.1 transaction docs); schema-validation failures
  on the wire are opaque 500s, so blind live iteration does not converge.
  Watching the real call's WS frames in the logged-in browser also works and
  is the only way to see side effects.
- The finance, mail, and terms verbs (`transaction charge|payment|refund|discount`,
  `transaction approve|cancel`, `invoice pdf`, `message send`,
  `document delete`, `terms accept|pdf`) ship **[chunk]**:
  payload shapes decoded statically, never invoked (finance/Xero coupling,
  real mail, contract state). To verify: observe the real UI actions' WS
  frames.
- `terms create|answer|delete` (`termsCreate`/`termsAnswer`/`termsDelete`) ship
  **[chunk]**, exposed with `--data`/`--answer` passthrough, payloads decoded
  statically from the §6.4 chunk but not yet live-trialed (all three alter
  contract state). `termsCreate`'s doc picks `name, text, required, type,
  category, channel, eventId`; `termsAnswer`/`termsAnswerMultiple` take
  `{termsId, answer}` with `answer` ∈ {Accepted 1, Rejected 2}. The policy's
  editable text is the `text` String field on the record itself (projected out
  of the read pub, §8), not a separate template: a new or corrected policy is a
  `termsCreate` with the new `text`, or a `$set` on `text` through the collection2
  `/terms-and-conditions/update` method. To finish verifying: trial `termsCreate`
  on a CRUDE TEST harness event per the policy above, or capture a real UI
  create/answer's frames.
- `service-booking confirm` (`eventConfirmServiceBooking`) ships uncalled: the
  likeliest verb to notify a supplier and raise the deposit charge, and the
  effect is server-side and unobservable on this supplier-less tenant (§6.1).
  To verify: observe the confirm's WS frames on a tenant with suppliers.
- `eventCancelWithWorkflow` stays uncalled (O-class: the name says it runs the
  cancellation workflow, which may cancel future charges, revoke portal access,
  and plausibly send mail). Plain `eventChangeStatus` to Cancelled is a silent
  no-op, so there is no harmless path to a cancelled state. To verify: observe
  a real cancellation's WS frames and check for mail/finance calls.
- `eventRestore` is refused for this account (`events.general.to-confirmed-pending`);
  its effect (and what status a restored event lands in) is unverified.
- Availability writes (`createAvailability`, `updateAvailability`,
  `deleteAvailability`) and tasting bookings (`eventAddTastingBooking`,
  `eventCancelBooking`) ship unverified (§6.2): windows surface on the public
  booking widget, and a tasting booking may mail the couple. `updateAvailability`
  is the one observed, from the web app, with the full `$set` §6.2 describes. To
  verify the rest: observe the real UI actions' WS frames.
- Outdated-client refusals: up to 1.8.1 crude sent no `setClientVersion` (§2), and
  Sonas refused its `PermissionMethod` calls with `<method>.outdatedClient` ("Your
  app version is outdated"), observed for `updateAvailability` (2026-11-21),
  `calendarEventDelete` (2026-11-23), `eventVerifyActivity` and
  `eventVerifyAllActivities` (2026-11-26) while the same calls from the web app's
  own connection succeeded. Every write method crude sends is a `PermissionMethod`,
  as is the read-style `eventCanChangeStatus`; subscriptions are unaffected.
  `calendarEventDelete` had worked from crude before, so the check came with a
  later release. crude now declares the version Sonas serves on every connection, as
  the web app does, and Sonas takes it (§2). No write has been tried since:
  `crude-sonas activity verify <activityId>` shows whether they are accepted. Take an
  entry that this account has already verified: only its date is stamped again, where
  another person's name might be replaced.
- `event leads` has named every status in its selector since the undercount of §6.3
  was found. `event export` reads the whole account with the same status selector
  **[live]**; the leads count itself has not been checked against a source whose
  number of leads is known, nor `eventsComposite` read from crude: when it delivers
  nothing the command says so and reads the leads one by one.
- T3 catalog reads were live in June 2026, and those tried since July delivered no rows. They now
  make the web app's own calls (§6.4), which have not been run from crude:
  `crude-sonas package list` shows whether the rows arrive, `crude-sonas user list` the
  same for the other publication, and `crude-sonas service get <id> --json` whether one
  record comes with its `options`. The catalog write-method args remain unconfirmed.
- Logging in from a machine Sonas does not trust: the web app enters a code, which crude
  cannot (§3). `XDG_STATE_HOME=$(mktemp -d) crude-sonas venue list` makes a new device of
  this one and leaves its trust alone; the email then shows whether a link still comes.
