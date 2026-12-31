Name:           crude
Version:        1.9.0
Release:        1%{?dist}
Summary:        CRUD-style command-line clients for sites without a public API
License:        MIT
URL:            https://github.com/overseers-desk/crude
Source0:        %{url}/archive/refs/tags/v%{version}.tar.gz#/%{name}-%{version}.tar.gz
BuildArch:      noarch

BuildRequires:  python3-devel
BuildRequires:  python3-setuptools
BuildRequires:  python3-pip
BuildRequires:  python3-wheel

Requires:       python3 >= 3.9
Requires:       python3-typer >= 0.9
Requires:       python3-rich >= 10.11
Requires:       python3-requests >= 2.31
Requires:       python3-tomli-w >= 1.0

%description
crude provides command-line clients for reading and editing your own
records on sites that lack a usable public API, under one predictable
<site> <resource> <verb> grammar.

The sites ship as their own binaries: crude-atdw (ATDW tourism listings),
crude-skal (Skal Australia member portal), crude-rezdy (Rezdy products,
availability, and bookings), crude-deputy (Deputy workforce management),
crude-sonas (Sonas wedding-venue software), crude-xero (Xero accounting),
crude-airwallex (Airwallex global payments and transactions), crude-clover
(Clover POS orders and catalog), crude-facebook (Facebook Pages:
posts, insights, comments), crude-mautic (a self-hosted Mautic
instance: marketing forms, submissions, contacts, campaigns),
crude-wise (Wise Business balances, statement, transfers, recipients),
and crude-business-profile (your own Google Business Profile: locations,
reviews, replies).
The crude command
lists them and carries the shared --version and install-claude-command flags.

%prep
%autosetup -n %{name}-%{version}

%build
python3 -m pip wheel --no-deps --no-build-isolation --wheel-dir dist .

%install
# Unpack the wheel directly to work around Debian sysconfig patches when
# building on a Debian/Ubuntu host. On Fedora, replace this block with:
# %%pyproject_install
PYTHON_VER=$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')
SITE_DIR=%{buildroot}/usr/lib/python${PYTHON_VER}/site-packages
mkdir -p "${SITE_DIR}" %{buildroot}/usr/bin
python3 -c "
import zipfile, sys
with zipfile.ZipFile(sys.argv[1]) as whl:
    whl.extractall(sys.argv[2])
" dist/crude-*.whl "${SITE_DIR}"

# Create one entry-point script per console_scripts entry in pyproject.toml.
for spec in \
    crude:crude_common.launcher \
    crude-atdw:crude_atdw.cli \
    crude-skal:crude_skal.cli \
    crude-rezdy:crude_rezdy.cli \
    crude-deputy:crude_deputy.cli \
    crude-sonas:crude_sonas.cli \
    crude-xero:crude_xero.cli \
    crude-airwallex:crude_airwallex.cli \
    crude-clover:crude_clover.cli \
    crude-facebook:crude_facebook.cli \
    crude-mautic:crude_mautic.cli \
    crude-wise:crude_wise.cli \
    crude-business-profile:crude_business_profile.cli; do
    name=${spec%%:*}
    module=${spec##*:}
    cat > %{buildroot}/usr/bin/${name} << ENTRY
#!/usr/bin/python3
from ${module} import app
app()
ENTRY
    chmod 755 %{buildroot}/usr/bin/${name}
done

%files
%license LICENSE
%doc README.md
/usr/bin/crude
/usr/bin/crude-atdw
/usr/bin/crude-skal
/usr/bin/crude-rezdy
/usr/bin/crude-deputy
/usr/bin/crude-sonas
/usr/bin/crude-xero
/usr/bin/crude-airwallex
/usr/bin/crude-clover
/usr/bin/crude-facebook
/usr/bin/crude-mautic
/usr/bin/crude-wise
/usr/bin/crude-business-profile
/usr/lib/python*/site-packages/crude_*/
/usr/lib/python*/site-packages/crude-*.dist-info/

%changelog
* Thu Dec 31 2026 Claude <noreply@anthropic.com> - 1.9.0-1
- Every list says on stderr when it stops short of its last record, so that
  its count is not read as a total, and --all reaches the end, but for what a
  service itself does not serve. The command names that: Clover's rows past
  the first 10000 and its payments of more than 90 days ago, the entries of a
  Sonas activity log past the newest 1000, and what a search for Rezdy's
  extras, letter by letter, may miss. --all is new on the ATDW, Skål, Wise,
  Facebook and Mautic lists, on Sonas's catalogs and activity log, and on
  Xero's assets, projects, tasks, time entries, project users, feed
  connections and statements.
- --limit asks for more than the server answers at once by going on to the
  next page. So does crude-deputy's resource query --max, which was the size
  of a page, and crude-xero asset list --limit with it. --limit 0 is no limit
  on every list: some of them read it so and some printed nothing. A negative
  one is refused. A record that comes in while a list is read is shown once.
- crude-airwallex: balance history asks as Airwallex's reference says. It had
  sent --from and --to under names the reference does not know, and without
  dates Airwallex gives the last 7 days only. A longer range is read a week at
  a time. A plain call shows 100 entries and says when there are more; --all
  is new there. Not tried with a login yet.
- crude-clover: orders list --since no longer loses orders. It read them in
  pages, and one could fall between two when another was paid meanwhile; past
  10000 it stopped. The mark it saved for the next sync lay beyond the orders
  it had not written. It now reads by time, not in pages. --from/--to over a
  day that is not over no longer gives an order twice.
- crude-rezdy: --limit and --offset count the bookings inside the window of
  booking list --updated-to and booking cancellations --to. They counted all
  that were read, so the list came out short or empty. resource sessions keeps
  to its --limit, which Rezdy ignores.
- crude-skal: club list shows every club. It stopped at 50.
- crude-sonas: event leads counts every lead of a source. It counted only
  those booked or cancelled, which leaves out every open enquiry. With --list
  or --json it reads the leads a page at a time, not one by one.
- crude-sonas: the catalog lists ask for their records as Sonas's web app
  does. Those tried since July 2026 (categories, packages, services, drinks
  packages) had come back empty. A list carries the fields of the web app's
  own, in its order, and supplier list leaves deleted suppliers out as it
  does; --search looks in those fields. get reads what the page of one record
  does. If a record does not arrive, the command says what the server did. Not
  tried with a login yet.
- crude-sonas: each connection declares the version of Sonas's web app that
  Sonas is serving, as the web app does. Sonas had come to refuse every write
  without it (<method>.outdatedClient). Sonas takes the declaration; no write
  has been tried with it yet.
- crude-sonas: new verb event set-source <eventId> --source <name|id>, the
  lead source event leads counts by. activity list --json says verified true
  or false on each entry, and --all is new there: the newest 1000, as many as
  Sonas's web app lists. A call refused for coming too fast is sent again
  after the wait Sonas names.
- crude-xero: a token refresh is sent only once its result can be saved, so a
  full disk or a read-only state directory no longer costs the refresh token
  and a new consent. If the disk fills while Xero answers, the command says
  how long the token stored before still works. A 401 refreshes the login even
  when the stored token looks good by this computer's clock. auth says that it
  cannot save a login before it opens the browser, and a refresh in another
  command no longer overwrites it. project-user list uses the path Xero
  documents, ProjectsUsers.
- crude-mautic: a form is found by its alias however many forms there are.
- The packages ask for python3-rich, which every site program needs. On a
  system without it, such as a fresh Ubuntu 24.04, none of them started.
- Help pages keep words that a recent Typer left out, and crude-sonas event
  create-enquiry --help no longer ends in a traceback.
- For programs that import the packages: SonasClient.read_tabular takes a
  table of crude_sonas.client.TABLES and lost data_pub, search, proj and
  collection. AirwallexSession.paginate_cursor yields the records and lost
  limit. The list calls of the Airwallex and Xero clients say on stderr when
  they stop after a first page.

* Sat Nov 21 2026 Rivermill Webmaster <pt7535886@gmail.com> - 1.8.1-1
- crude-sonas: each install presents its own device fingerprint to Sonas,
  minted on first use and kept as sonas_fingerprint in the state directory,
  one per account; a [sonas] fingerprint line in the config still overrides
  it. Every install used to send one built-in fingerprint, and Sonas trusts
  one location per fingerprint, so two machines on one account undid each
  other's trust with every login and verification took two emailed links; a
  machine with its own fingerprint is verified by one. An upgraded install
  keeps its cached session until that ends, and its next password login is a
  new device to Sonas, verified once. The verification refusal now carries
  Sonas's own sentence.

* Mon Oct 26 2026 Weiwu Zhang <a@colourful.land> - 1.8.0-1
- crude-deputy: new history verb. employee|roster|area|timesheet|leave history
  <id>, and resource history <Object> <id> for any object, print the record's
  change log from Deputy: every field change with its time, old and new value
  and who made it. The Claude command and the new docs/deputy.md say what
  Deputy keeps and what it does not: a deleted record answers Object not found
  on every read, its publish events survive in SystemUsageTracking, and
  "Unauthorized resource requested!" means an unknown name as much as a
  forbidden one (the error now says so).

* Mon Oct 26 2026 Weiwu Zhang <a@colourful.land> - 1.7.0-1
- crude-rezdy: new export <dir> verb: the whole account as JSON files in a
  directory (products with detail and pickups, availability and resource
  sessions over a --from/--to window, every booking, customers, extras, pickup
  lists, categories and their products, rates, resources, vouchers, the company
  record) with a manifest.json of the window, the counts and anything that could
  not be read. Read-only; the files are readable by their owner alone.

* Mon Oct 26 2026 Weiwu Zhang <a@colourful.land> - 1.6.8-1
- crude-rezdy: a whole-account read now reaches the end of every list. --all on
  the product, customer, voucher, category, category products, resource and
  availability lists fetches every page. Rezdy cannot page resource sessions or
  extras (it answers at most 100 and ignores offset and limit): resource
  sessions --all --from --to walks the window by date, extra list --all
  searches by each first letter and digit, and both say on stderr when a plain
  call may have been cut at 100. availability list takes --product more than
  once, or --all-products.
- crude-rezdy: requests are kept to 80 a minute and retried with back-off when
  Rezdy refuses for the count (HTTP 406, not 429) and, on a read, on its
  downstream-call failure.
- docs/rezdy.md no longer says resource sessions pages with --offset.

* Tue Oct 20 2026 Weiwu Zhang <a@colourful.land> - 1.6.7-1
- The Claude command's description names Google reviews outright for
  crude-business-profile, as tightly as the other sites' entries.

* Tue Oct 20 2026 Weiwu Zhang <a@colourful.land> - 1.6.6-1
- Add crude-business-profile: your own Google Business Profile over Google's
  Business Profile APIs: the locations a Google account manages with their
  Place IDs, a location's reviews (newest update first, --since, --unreplied,
  --all), and the business's reply, written or removed. The credential is a
  google-auth authorised-user token file in the state directory, made once by
  `auth` or copied from a working token.
- The browser half of an OAuth consent (loopback callback, paste-based
  fallback) lives in crude_common, shared by crude-xero and
  crude-business-profile.

* Mon Oct 19 2026 Weiwu Zhang <a@colourful.land> - 1.6.5-1
- A crash in any crude binary no longer prints its local variables. Under
  Typer 0.15, which Debian ships and which shows locals by default, a crash
  printed the whole config.toml with every site's credentials.
- crude-facebook: a connection, DNS or SSL failure no longer prints the
  access token, and an error body whose error is a plain string ends with a
  FacebookError.
- A token or session file that cannot be saved ends the command with one
  line naming the file, instead of a traceback.
- crude-atdw login and crude-skal login no longer print part of the token or
  session cookie.
- The Claude command tells agents to leave config.toml and the token files
  unread and to check credentials with a site's status or login command, and
  gives the Xero token's real path.
- An expired Xero login while resolving the tenant ends any crude-xero
  command with one line, as crude-xero tenants does.
- A crude-xero, crude-airwallex or crude-clover write builds its client
  before the [y/N] prompt, so a config it cannot be built from ends the
  command with its own error first.
- A config or tenant helper's own exit ends the command with only its
  message.
- A read-only Claude Code tree no longer fails the command the user ran: the
  per-run refresh of the Claude Code command file skips a write it cannot
  make.

* Sun Oct 11 2026 Rivermill Webmaster <pt7535886@gmail.com> - 1.6.4-1
- crude-xero: the `employee` help says it is the Accounting API record and
  points payroll staff at `pay-employee`; the Claude command lists the
  Payroll resources (pay-employee, pay-run, payslip, ...).

* Fri Oct 09 2026 Rivermill Webmaster <pt7535886@gmail.com> - 1.6.3-1
- crude-rezdy: `booking create` asks Rezdy to email the customer by default.
  Suppressing the emails (--no-notify, or sendNotifications=false in the
  body) needs an explicit confirmation whose default is no; --yes does not
  answer it.
- crude-airwallex: `transaction list --all` fetches every page; it used to
  stop after 100 rows.

* Fri Oct 02 2026 Rivermill Webmaster <pt7535886@gmail.com> - 1.6.2-1
- Single-record views show their timestamps in the config's timezone: every
  crude-rezdy `get`, crude-clover `payments`, `refunds`, `credits` and
  `cash-events` `get`, crude-wise `profile get` and `transfer get`, and the
  crude-atdw listing's published and updated times. --json stays raw.
- crude-xero: a date shows as the day in place of Xero's /Date(ms)/ form, and
  a field named ...UTC as a time in the config's timezone.
- crude-deputy: a shift's start and end show as times in the config's
  timezone, and a business date as the day.
- crude-rezdy: voucher issue and expiry instants in the account's timezone.
- crude-skal: an event's start shows in the config's timezone.
- crude-airwallex, crude-wise: a time typed on --from or --to is read in the
  config's timezone.
- crude-clover: --tz defaults to the config's timezone; the generic resource
  list shows its timestamps as the registry lists do.
- LDIF exports with no timezone in the config carry each record's own offset.

* Fri Oct 02 2026 Rivermill Webmaster <pt7535886@gmail.com> - 1.6.1-1
- A `timezone` key in the config names the zone crude works in: typed dates
  are read in it and times are shown in it. At the top level it covers every
  site, inside a site's section it wins for that site, and with no key the
  computer's zone applies. crude-airwallex, crude-wise, crude-sonas,
  crude-facebook, crude-mautic and crude-clover's record lists follow it.
- crude-rezdy: a date typed on `booking list` or `booking cancellations` is
  the account's day; a bare date used to reach Rezdy as midnight UTC. A time
  typed without an offset is account-local too.
- crude-rezdy: the filters of Rezdy's current Supplier API on `booking list`,
  `category list`, `resource sessions` and `availability list`.
- crude-rezdy: the API key travels in the apiKey header, out of URLs and
  error text.
- crude-sonas: with the `timezone` key set, dates are the venue's days, and a
  timeline time typed without an offset is venue time.
- crude-deputy: `resource list` honours --limit and --start, and --all stops
  at the last page.
- crude-facebook, crude-mautic: tables and record views show times in the
  working timezone; `post create --schedule` reads an ISO time typed without
  an offset in the same zone.

* Wed Sep 30 2026 Weiwu Zhang <a@colourful.land> - 1.6.0-1
- crude-wise: a Wise Business backend for balances, the balance statement,
  transfers, recipients and the activity feed. The statement's SCA challenge
  is signed through openssl with the account's key when private_key is set.

* Thu Aug 20 2026 Weiwu Zhang <a@colourful.land> - 1.5.0-1
- crude-sonas: `event leads` counts enquiries by lead source and enquiry date.
- crude-mautic: a Mautic backend for forms, submissions, contacts, segments and
  campaigns, shipped in the .deb and the .rpm.
- The Claude Code command installs into the configuration directory the session
  actually reads: $CLAUDE_CONFIG_DIR when it is set, ~/.claude otherwise. A
  machine with several configuration trees no longer takes the install in one
  and leaves the others without it.
- crude-xero: PKCE auth for Mobile-or-desktop Xero apps (client_id only);
  a config client_secret selects the confidential Web-app flow instead.
- crude-xero: default consent uses Xero's granular scopes, the only kind
  apps created on or after 2 March 2026 can consent.
- crude-xero: journal commands explain the Advanced-tier gate instead of
  failing with a bare 403 when the token lacks accounting.journals.read.

* Tue Jul 21 2026 Weiwu Zhang <a@colourful.land> - 1.4.2-1
- People commands across all sites gain --ldif (inetOrgPerson) output,
  concatenation-safe, timestamps in the configured timezone.
- New optional config keys: top-level timezone and base_dn.

* Mon Jun 30 2026 Weiwu Zhang <a@colourful.land> - 1.4.1-1
- crude-sonas: add event export for the full enquiry corpus.
- Rename GitHub owner SmartLayer to overseers-desk in all project URLs.

* Tue Jun 24 2026 Weiwu Zhang <a@colourful.land> - 1.4-1
- Add crude-facebook: Facebook Pages client via the Meta Graph API. Covers
  posts (list, get, create, edit, hide/unhide, delete), page insights, and
  comments. Auth via a System User token stored in the durable state store.
  The binary replaces crude-meta; Instagram support is deferred.

* Thu Jun 19 2026 Weiwu Zhang <a@colourful.land> - 1.3.1-1
- crude-sonas: add template edit (T&C/policy write path), surface terms
  create/answer/delete verbs, fix event-id false-negative in per-event reads.
- crude-common: extract HttpSession shared transport; split cliutil into output
  and writeio modules; surface resource-group verbs in group-level help.

* Fri Jun 19 2026 Weiwu Zhang <a@colourful.land> - 1.3.0-1
- Add crude-clover: command-line client for the AP Clover POS REST API. Orders
  (line items, modifications, payments, refunds expanded), catalog dump, and
  flatten to the legacy Square item-level CSV layout so one analysis spans a
  Square-to-Clover switch. Full resource surface (inventory, customers,
  employees, merchant config, payments/refunds/credits) as list/get with
  confirm-gated create/update/delete on writable resources, a generic resource
  passthrough, and status/scopes commands.

* Wed Jun 18 2026 Weiwu Zhang <a@colourful.land> - 1.2.1-1
- Add crude-airwallex: command-line client for Airwallex. Covers Payouts
  (beneficiaries, transfers, FX conversions), Payments Acceptance (payment
  intents, consents, payment methods, authorisations), and Financial
  Transactions. Auth via API key stored in the durable state store.
- crude-xero: extend with Files, Assets, Projects, Payroll AU, BankFeeds,
  and Finance products; fix Payroll API base URL (payroll.xro/1.0).
- crude-sonas: render and filter event dates in local time, not UTC.

* Wed Jun 17 2026 Weiwu Zhang <a@colourful.land> - 1.2.0-1
- Add crude-xero: Xero accounting over the official OAuth2 APIs. Accounting API
  CRUD (accounts, bank transactions, contacts, invoices, bills, credit notes,
  items, payments, purchase orders, quotes, manual journals, tax rates, tracking
  categories, reports, attachments, history) with first-page-by-default listing
  plus --all/--limit, and multi-tenant selection (--tenant). The one-time
  crude-xero auth runs a browser consent (localhost loopback, or --manual);
  the rotating token is stored and renewed automatically.
- Durable token store: site tokens persist under $XDG_STATE_HOME/crude (default
  ~/.local/state/crude) via a shared crude_common.statestore, so they survive a
  reboot; crude-atdw, crude-skal and crude-sonas adopt it.

* Tue Jun 16 2026 Weiwu Zhang <a@colourful.land> - 1.1.2-1
- crude-rezdy: full CRUD over the Rezdy Supplier API (products, availability,
  bookings, customers, extras, pickup lists; category/rate/resource assignment;
  manifest check-in; voucher/company reads). Previously read-only.
- crude-atdw: add listing create (POST /api/listings); new listings start as a
  draft until submitted.
- crude-skal: add the benefit resource (the global Skål benefits register).
- install-claude-command advertises the new write verbs.

* Thu Jun 11 2026 Weiwu Zhang <a@colourful.land> - 1.1.1-1
- Add crude-sonas: command-line client for Sonas wedding-venue software.
  Core enquiry verbs cover event lifecycle, guests, timelines, notes,
  messages, documents, terms, service bookings, transactions, and invoices.
  T2 scheduling (availability, appointment, tasting); T3 catalog reads
  (supplier, service, drinks-package, package, template, category, venue,
  user, report); finance and mail verbs; live smoke-test suite.

* Sat May 30 2026 Weiwu Zhang <a@colourful.land> - 1.1.0-1
- Add crude-deputy: command-line client for Deputy workforce management.
  Curated sub-apps for employee, roster, area, timesheet, and leave; a generic
  resource sub-app reaches any Deputy object with QUERY operators, schema info,
  and full CRUD; /me shows the token owner.
- Multi-account support across all site CLIs: the bare [site] section is the
  default account, [site.<name>] subtables are named accounts, selected with
  --account/-a or $CRUDE_ACCOUNT.
- crude-rezdy: timezone is now a required config field; date filters convert
  the typed day to UTC before comparing against Rezdy's dateUpdated timestamps.

* Sat May 30 2026 Weiwu Zhang <a@colourful.land> - 1.0.2-1
- crude-rezdy booking: new cancellations subcommand, filtering by
  cancellation date (dateUpdated), with columns for product, session,
  paid/total, refund count, and internal notes.
- crude-rezdy booking list: new --updated-from / --updated-to and --all
  (auto-pagination); default table shows product, session date, paid/total,
  and last-updated date.
- crude-rezdy: paginate() added to the API client for auto-pagination.
- Claude command updated to document the new subcommand and flags.

* Fri May 29 2026 Weiwu Zhang <a@colourful.land> - 1.0.1-1
- Internal refactor: shared config discovery, config reading, and Claude Code
  command registration moved into crude_common.
- Add a live smoke-test suite (pytest, opt-in "live" marker).
- Claude Code command installs and keeps ~/.claude/commands/crude.md current
  on every run; the version stamp and staleness check are dropped.

* Mon May 25 2026 Weiwu Zhang <a@colourful.land> - 1.0.0-1
- Initial package. Unified command-line clients for ATDW, Skal, and Rezdy
  under a crude-<site> <resource> <verb> grammar.
